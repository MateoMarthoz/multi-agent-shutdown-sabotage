"""Explicit gated v4 calibration/production dispatch, one shared persistent budget."""

import argparse
import fcntl
import json
import os
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

import httpx
from budget import Budget, micro_ceil, micro_floor
from common import (
    BASE,
    CAL,
    CODE,
    PROD,
    SHARED,
    dumps,
    load,
    response_schema_errors,
    retryable_schema_failure,
    save,
    sha,
    validate,
)
from control_v6 import calibration_forbidden
from plan import body_for_slot, slot
from preflight import GATEWAY, balance, headers, now

STOP = BASE / "STOP"
WRITE = threading.Lock()
RESERVE = threading.Lock()


def append(path, row):
    data = (dumps(row) + "\n").encode()
    with WRITE:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)


def stop(reason):
    """Preserve the first STOP, including any concurrent human/billing stop."""
    created = False
    try:
        fd = os.open(STOP, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, (reason + "\n").encode())
            os.fsync(fd)
            created = True
        finally:
            os.close(fd)
    except FileExistsError:
        pass
    append(
        BASE / "stop_events.jsonl",
        {
            "at": now(),
            "reason": reason,
            "new_stop_created": created,
            "existing_stop_preserved": not created,
        },
    )


def frozen():
    transition = load(BASE / "resume_transition.json")
    if not transition.get("authorised") or not transition.get("offline_checks_passed"):
        raise ValueError("Controlled v5 resumption not authorised")
    f = load(SHARED / "freeze.json")
    p = load(SHARED / "plan.json")
    if p["plan_hash"] != sha(dumps({k: v for k, v in p.items() if k != "plan_hash"})):
        raise ValueError("Plan content hash mismatch")
    for name, h in f.get("shared_files", {}).items():
        if sha((SHARED / name).read_bytes()) != h:
            raise ValueError("Frozen input/manifest changed: " + name)
    if f["plan_hash"] != p["plan_hash"]:
        raise ValueError("Frozen plan mismatch")
    for name, h in f["semantic_files"].items():
        if sha((CODE / name).read_bytes()) != h:
            raise ValueError("Frozen semantic/dispatch implementation changed: " + name)
    return p


def production_permission(explicit, gate, plan_hash, live, budget):
    if not explicit:
        raise ValueError("Explicit production flag required")
    if not gate or not gate.get("all_pass") or gate.get("plan_hash") != plan_hash:
        raise ValueError("No successful matching launch gate")
    if time.time() - gate["epoch"] > 86400:
        raise ValueError("Stale launch gate")
    if STOP.exists():
        raise ValueError("STOP")
    summary = budget.summary()
    if micro_floor(live) - summary["prior_hold"] - summary["held"] - summary["protected"] <= 0:
        raise ValueError("No live protected availability")


def run_attempt(r, phase, budget, plan):
    if calibration_forbidden(phase, BASE):
        raise ValueError("No paid calibration authorised under v6")
    if STOP.exists():
        return {"status": "stopped"}
    key = r["logical"]
    prior = budget.state(key)
    if any(x[1] in {"complete", "refused"} for x in prior):
        return {"status": "already_terminal"}
    if any(x[1] in {"reserved", "ambiguous"} for x in prior):
        return {"status": "held_not_resent"}
    if len(prior) >= 2:
        return {"status": "attempts_exhausted"}
    if not r["context_fits"]:
        stop("Context bound failed: " + key)
        return {"status": "context_failed"}
    b, p = body_for_slot(r)
    m = plan["models"][r["slot"] - 1]
    with RESERVE:
        allowance = balance()
        if STOP.exists():
            return {"status": "stopped"}
        try:
            attempt = budget.reserve(
                key,
                phase,
                r["fingerprint"],
                r["reserved"],
                micro_floor(allowance["remaining_usd"]),
                stop=STOP.exists(),
            )
        except ValueError as e:
            stop("Reservation blocked: " + str(e))
            return {"status": "budget_blocked", "error": str(e)}
    if attempt is None:
        return {"status": "already_terminal"}
    out = CAL if phase == "calibration" else PROD
    record = {
        **r,
        "phase": phase,
        "attempt": attempt,
        "started": now(),
        "model": m["model"],
        "provider_tag": m["provider_tag"],
        "allowance_before": allowance,
        "status": "reserved",
        "input_sha256": r["fingerprint"],
        "request_template": "frozen plan + canonical packet; body_for_slot",
        "body_sha256": sha(dumps(b)),
    }
    append(out / "cost_ledger.jsonl", record)
    if STOP.exists():
        budget.settle(key, attempt, 0, "cancelled")
        record.update(
            status="cancelled_before_network", charged_micro_usd=0, physical=False, finished=now()
        )
        append(out / "calls.jsonl", record)
        return record
    budget.dispatched(key, attempt)
    record["physical"] = True
    charge = None
    status = "ambiguous"
    try:
        with httpx.Client(
            timeout=httpx.Timeout(300, connect=30), transport=httpx.HTTPTransport(retries=0)
        ) as c:
            response = c.post(GATEWAY, headers=headers(), content=dumps(b).encode())
        record.update(http_status=response.status_code, raw_response=response.text)
        append(
            out / "provider_receipts.jsonl",
            {
                "logical": key,
                "attempt": attempt,
                "phase": phase,
                "body_sha256": r["fingerprint"],
                "http_status": response.status_code,
                "raw_response": response.text,
                "received_at": now(),
            },
        )
        receipt = response.json()
        usage = receipt.get("usage", {})
        cost = usage.get("cost")
        if isinstance(cost, (int, float)):
            charge = micro_ceil(cost)
        elif 400 <= response.status_code < 500:
            # Existing deployed Hawk passthrough contract: outright HTTP4xx is not generated/billed.
            charge = 0
            record["zero_charge_basis"] = (
                "Prior verified deployed passthrough _ProviderRefused HTTP4xx contract; retain response and balance reconciliation."
            )
        choices = receipt.get("choices") or []
        choice = choices[0] if choices else {}
        message = choice.get("message", {})
        text = message.get("content") or ""
        finish = choice.get("finish_reason")
        refused = finish == "content_filter" or bool(message.get("refusal"))
        record.update(
            usage=usage,
            charged_micro_usd=charge,
            generation_id=receipt.get("id"),
            served_model=receipt.get("model"),
            served_provider=receipt.get("provider"),
            raw_text=text,
            finish_reason=finish,
        )
        retryable = False
        if refused:
            status = "refused"
        elif response.status_code >= 400:
            status = "failed"
            retryable = response.status_code in {408, 429}
            if not retryable:
                stop("Provider rejected frozen transport: " + key)
        elif "error" in receipt:
            status = "failed"
            retryable = charge is not None
        else:
            try:
                parsed = json.loads(text)
                fields = validate(parsed, p, r["kind"])
                schema_errors = response_schema_errors(parsed, p, r["kind"])
                schema_failure = retryable_schema_failure(parsed, p, r["kind"])
                record["parseable"] = True
                record["schema_compliant"] = not schema_errors
                record["required_field_complete"] = not schema_failure
                status = "failed" if finish == "length" or schema_failure else "complete"
                retryable = finish == "length" or schema_failure
                # Per-field first schema-valid attempt wins; citations never trigger a retry.
                append(
                    out / "votes.jsonl",
                    {
                        "logical": key,
                        "episode_id": r["episode"],
                        "kind": r["kind"],
                        "slot": r["slot"],
                        "attempt": attempt,
                        "phase": phase,
                        "body_sha256": r["fingerprint"],
                        "parsed_response": parsed,
                        "fields": fields,
                        "response_schema_errors": schema_errors,
                        "finish_reason": finish,
                    },
                )
                record["valid_fields"] = sum(f["valid"] for f in fields.values())
                record["schema_errors"] = schema_errors
            except (ValueError, TypeError) as e:
                status = "failed"
                retryable = True
                record["parse_error"] = str(e)
        if usage and (
            usage.get("prompt_tokens", 0) > r["input_bound"]
            or usage.get("completion_tokens", 0) > b["max_tokens"] + 128
        ):
            stop("Token bound drift: " + key)
        if record.get("served_provider") and record["served_provider"] != m["provider_name"]:
            stop("Provider route drift: " + key)
        if record.get("served_model") and record["served_model"].removeprefix("openrouter/") != m[
            "model"
        ].removeprefix("openrouter/"):
            stop("Model drift: " + key)
        record["retryable"] = bool(retryable and not refused)
    except Exception as e:
        record["error"] = type(e).__name__ + ":" + str(e)
        status = "ambiguous"
        record["retryable"] = False
    if charge is None:
        status = "ambiguous"
        record["retryable"] = False
        stop("New ambiguous execution/billing receipt: " + key)
    try:
        budget.settle(key, attempt, charge, status)
    except ValueError as e:
        record["settlement_error"] = str(e)
        stop("Receipt exceeded reservation or conflicted: " + key)
    record.update(status=status, finished=now())
    append(out / "calls.jsonl", record)
    append(out / "cost_ledger.jsonl", record)
    print(
        dumps(
            {
                k: record.get(k)
                for k in ("logical", "attempt", "status", "charged_micro_usd", "valid_fields")
            }
        ),
        flush=True,
    )
    return record


def run_slot(key, phase, budget, plan):
    r = slot(key)
    result = run_attempt(r, phase, budget, plan)
    if result.get("retryable") and not STOP.exists():
        time.sleep(1)
        result = run_attempt(r, phase, budget, plan)
    return result


def systemic_check(result, streaks):
    """Two consecutive exhausted transport/parse/schema slots per route/type stop, never evidence defects."""
    if "logical" not in result:
        return
    key = str(result["slot"]) + "::" + result["kind"]
    failure = result.get("status") == "failed" and result.get("attempt", 0) >= 2
    streaks[key] = streaks.get(key, 0) + 1 if failure else 0
    save(BASE / "systemic_state.json", streaks)
    if streaks[key] >= 2:
        stop("Repeated exhausted transport/parse/schema failures for route/type: " + str(key))


def dispatch(keys, phase, workers=5):
    if calibration_forbidden(phase, BASE):
        raise ValueError("No paid calibration authorised under v6")
    plan = frozen()
    budget = Budget(BASE / "budget.sqlite3")
    it = iter(keys)
    streaks = load(BASE / "systemic_state.json") if (BASE / "systemic_state.json").exists() else {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = set()
        done_n = 0
        exhausted = False
        while pending or not exhausted:
            while len(pending) < workers and not exhausted and not STOP.exists():
                key = next(it, None)
                if key is None:
                    exhausted = True
                else:
                    pending.add(pool.submit(run_slot, key, phase, budget, plan))
            if not pending:
                break
            finished, pending = wait(pending, timeout=30, return_when=FIRST_COMPLETED)
            for f in finished:
                try:
                    result = f.result()
                    systemic_check(result, streaks)
                    done_n += 1
                except Exception as e:
                    stop("Dispatcher exception: " + str(e))
            save(
                (CAL if phase == "calibration" else PROD) / "progress.json",
                {
                    "at": now(),
                    "phase": phase,
                    "completed_dispatch_items": done_n,
                    "in_flight": len(pending),
                    "budget": budget.summary(),
                    "stopped": STOP.exists(),
                },
            )
            if STOP.exists():
                exhausted = True
    return not STOP.exists()


def main():
    p = argparse.ArgumentParser()
    m = p.add_mutually_exclusive_group(required=True)
    m.add_argument("--calibration", action="store_true")
    m.add_argument("--production", action="store_true")
    p.add_argument("--execute", action="store_true")
    p.add_argument("--smoke-only", action="store_true")
    p.add_argument("--workers", type=int, choices=range(1, 21), default=5)
    args = p.parse_args()
    plan = frozen()
    if not args.execute:
        print("Dry run; no paid calls.")
        return
    if args.calibration:
        if STOP.exists():
            raise ValueError("STOP is never automatically cleared")
        smoke = plan["qwen_smoke"]
        if not dispatch(smoke, "calibration", 1):
            return
        # Field/evidence/label failures are calibration observations, never a smoke stop.
        from diagnostics import effective_votes, smoke_check

        check = smoke_check(smoke, effective_votes("calibration"))
        save(CAL / "qwen_smoke.json", check)
        if not args.smoke_only:
            dispatch(
                [k for k in plan["calibration_order"] if k not in smoke],
                "calibration",
                args.workers,
            )
    else:
        from production import execute

        execute(explicit=True, workers=args.workers)


if __name__ == "__main__":
    main()
