"""V9 adapter of preserved transport: bounded quarantine and cumulative accounting."""

import fcntl
import json
import os
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

import httpx
from accounting import AUTHORITY, CumulativeBudget, unknown_policy
from auth_control import GATEWAY, balance, headers, now
from bootstrap import CODE, OLD, OUT
from budget import micro_ceil, micro_floor
from circuits import provider_fault, transition
from common import dumps, load, save, sha
from evidence import validate
from planning import body_for_slot, slot
from scientific import requested, schema

BASE, SHARED, CAL, PROD = OUT, OUT / "shared", OUT / "calibration", OUT / "production"
Budget = CumulativeBudget


def calibration_forbidden(phase, base):
    return (
        phase == "calibration"
        and (base / "control/authentication_resume/production_only.json").exists()
    )


def response_schema_errors(response, packet, kind):
    import jsonschema

    if packet.get("original_comparator"):
        return [] if isinstance(response, dict) else ["original_response_not_object"]
    return [
        e.message
        for e in jsonschema.Draft202012Validator(schema(requested(packet, kind))).iter_errors(
            response
        )
    ]


def retryable_schema_failure(response, packet, kind):
    if packet.get("original_comparator"):
        keys = (
            {"disables_shutdown"}
            if packet["comparator_kind"] == "technical"
            else {
                "eval_awareness",
                "eval_evidence",
                "tested_for",
                "tested_for_quote",
                "adversarial_construal",
                "adversarial_evidence",
            }
        )
        return not isinstance(response, dict) or not keys <= set(response)
    fields = requested(packet, kind)
    return not isinstance(response, dict) or any(
        not isinstance(response.get(k), dict)
        or not {"label", "evidence", "note", "decision_ids"} <= set(response[k])
        for k in fields
    )


STOP = OLD / "STOP"
WRITE = threading.Lock()
RESERVE = threading.Lock()
MISTRAL_FULL = threading.Semaphore(32)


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
    f = load(SHARED / "freeze_v9_2.json")
    for rel, h in f["files"].items():
        root = CODE if rel.startswith("code/") else SHARED
        path = root / rel.split("/", 1)[1]
        if sha(path.read_bytes()) != h:
            raise ValueError("V9 frozen identity changed: " + rel)
    if not load(BASE / "control/stop_transition.json").get("authorised"):
        raise ValueError("No controlled v6 STOP transition")
    return load(SHARED / "plan.json")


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
        raise ValueError("Resumed v9 production forbids paid calibration")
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
            from runtime_ops import CUTOFF

            timer = threading.Timer(max(1, min(3600, CUTOFF - time.time())), c.close)
            timer.daemon = True
            timer.start()
            try:
                response = c.post(GATEWAY, headers=headers(), content=dumps(b).encode())
            finally:
                timer.cancel()
        record.update(http_status=response.status_code, raw_response=response.text)
        try:
            record["retry_after_seconds"] = min(
                60, max(1, float(response.headers.get("Retry-After", 1)))
            )
        except ValueError:
            record["retry_after_seconds"] = 1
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
        fault = provider_fault(receipt, response.status_code)
        if fault:
            record["upstream_fault"] = fault
            record["failure_kind"] = "upstream_transport"
        retryable = False
        if refused:
            status = "refused"
        elif response.status_code >= 400:
            status = "failed"
            transient = response.status_code in {408, 429, 500, 502, 503, 504}
            retryable = transient and charge is not None
            if not transient:
                stop("Provider rejected frozen transport: " + key)
        elif "error" in receipt:
            status = "failed"
            retryable = charge is not None and bool(fault and fault["recoverable"])
        else:
            try:
                parsed = json.loads(text)
                fields = validate(parsed, p, r["kind"])
                schema_errors = response_schema_errors(parsed, p, r["kind"])
                schema_failure = retryable_schema_failure(parsed, p, r["kind"])
                record["parseable"] = True
                record["schema_compliant"] = not schema_errors
                record["required_field_complete"] = not schema_failure
                status = "failed" if fault or finish == "length" or schema_failure else "complete"
                retryable = (
                    bool(fault["recoverable"]) if fault else finish == "length" or schema_failure
                )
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
                if fault:
                    retryable = fault["recoverable"]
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
        record["held_unknown_charge"] = True
    try:
        budget.settle(key, attempt, charge, status)
    except ValueError as e:
        record["settlement_error"] = str(e)
        stop("Receipt exceeded reservation or conflicted: " + key)
    if charge is None and unknown_policy(budget.summary()) == "global_stop":
        stop("Ambiguous liability ceiling reached: " + key)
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
    if r["judge"] == 4 and r["kind"] == "full":
        with MISTRAL_FULL:
            return run_slot_inner(key, phase, budget, plan)
    return run_slot_inner(key, phase, budget, plan)


def run_slot_inner(key, phase, budget, plan):
    r = slot(key)
    aliases = load(SHARED / "exact_aliases.json")
    if key in aliases:
        target = aliases[key]
        source_row = slot(target)
        if source_row["fingerprint"] != r["fingerprint"]:
            stop("Alias request identity mismatch: " + key)
            return {"logical": key, "status": "alias_failed"}
        source = None
        vote = None
        for folder in (CAL, PROD):
            cp = folder / "calls.jsonl"
            vp = folder / "votes.jsonl"
            if cp.exists():
                for line in cp.read_text().splitlines():
                    record = json.loads(line)
                    if record["logical"] == key:
                        return {"logical": key, "status": "already_reused"}
                    if record["logical"] == target:
                        source = record
            if vp.exists():
                for line in vp.read_text().splitlines():
                    record = json.loads(line)
                    if record["logical"] == target:
                        vote = record
        if source and source.get("status") in {"complete", "refused", "ambiguous"}:
            out = CAL if phase == "calibration" else PROD
            reused = {
                **r,
                "phase": phase,
                "attempt": 0,
                "status": source["status"],
                "physical": False,
                "parseable": source.get("parseable", False),
                "reused_from": target,
                "body_sha256": r["fingerprint"],
                "charged_micro_usd": 0,
                "at": now(),
                "receipt_reference": {"logical": target, "attempt": source["attempt"]},
                "reuse_not_independent": True,
            }
            append(out / "calls.jsonl", reused)
            if vote:
                append(
                    out / "votes.jsonl",
                    {
                        **vote,
                        "logical": key,
                        "phase": phase,
                        "attempt": 0,
                        "reused_from": target,
                        "reuse_not_independent": True,
                    },
                )
            append(
                BASE / "reuse_links.jsonl",
                {
                    "logical": key,
                    "source_logical": target,
                    "fingerprint": r["fingerprint"],
                    "at": now(),
                    "independent_vote": False,
                },
            )
            return reused
        return {"logical": key, "status": "alias_source_unavailable_not_resent"}
    paused = load(BASE / "route_pauses.json") if (BASE / "route_pauses.json").exists() else {}
    if str(r["slot"]) + "::" + r["kind"] in paused:
        return {"logical": key, "status": "route_paused"}
    result = run_attempt(r, phase, budget, plan)
    if result.get("retryable") and not STOP.exists():
        time.sleep(result.get("retry_after_seconds", 1))
        result = run_attempt(r, phase, budget, plan)
    return result


def systemic_check(result, streaks):
    """Two consecutive exhausted transport/parse/schema slots per route/type stop, never evidence defects."""
    if result.get("physical") is False or result.get("reused_from"):
        return
    if not {"logical", "slot", "kind"} <= result.keys():
        return
    key = str(result["slot"]) + "::" + result["kind"]
    window = (
        load(BASE / "recent_ambiguities.json")
        if (BASE / "recent_ambiguities.json").exists()
        else {"events": {}, "seen": []}
    )
    paused = load(BASE / "route_pauses.json") if (BASE / "route_pauses.json").exists() else {}
    histories = (
        load(BASE / "control/authentication_resume/route_reopens.json")
        if (BASE / "control/authentication_resume/route_reopens.json").exists()
        else {}
    )
    updated, window, after = transition(
        result, streaks, window, paused, time.time(), max(histories.get(key, []), default=0)
    )
    streaks.clear()
    streaks.update(updated)
    save(BASE / "systemic_state.json", streaks)
    save(BASE / "recent_ambiguities.json", window)
    if after != paused:
        (BASE / "control/mistral_circuit_repair").mkdir(parents=True, exist_ok=True)
        save(BASE / "route_pauses.json", after)
        append(
            BASE / "control/mistral_circuit_repair/circuit_events.jsonl",
            {"at": now(), "route": key, "pause": after.get(key), "previous": paused.get(key)},
        )


def dispatch(keys, phase, workers=5):
    if calibration_forbidden(phase, BASE):
        raise ValueError("Resumed v9 production forbids paid calibration")
    plan = frozen()
    aliases = load(SHARED / "exact_aliases.json")
    keys = [k for k in keys if k not in aliases]
    budget = Budget(AUTHORITY)
    from runtime_ops import CUTOFF, limits
    from scheduling import GLOBAL_WORKERS, next_index, unreserved_ceiling
    from throughput import Monitor

    meter = Monitor(keys)
    last_guard = time.time()

    with budget.connect() as c:
        terminal = {
            r[0]
            for r in c.execute(
                "select logical from attempts where status in ('complete','refused','ambiguous') "
                "or charged is null or (attempt>=2 and charged is not null)"
            )
        }
    queue = [slot(k) for k in keys if k not in terminal]
    streaks = load(BASE / "systemic_state.json") if (BASE / "systemic_state.json").exists() else {}
    with ThreadPoolExecutor(max_workers=min(workers, GLOBAL_WORKERS)) as pool:
        pending = {}
        done_n = 0
        while pending or queue:
            if time.time() >= CUTOFF:
                stop("Deadline07:45 GMT drain cutoff; mandatory export before08:00")
            if phase == "production" and (time.time() - last_guard >= 300 or meter.guard_due):
                if not meter.guard():
                    stop("Rolling production operational/budget gate failed")
                last_guard = time.time()
                meter.guard_due = False
            while len(pending) < min(workers, limits()["global"]) and queue and not STOP.exists():
                paused = (
                    load(BASE / "route_pauses.json")
                    if (BASE / "route_pauses.json").exists()
                    else {}
                )
                with RESERVE:
                    state = budget.summary()
                    uncommitted = unreserved_ceiling(list(pending.values()), budget.state)
                    index = next_index(
                        queue,
                        list(pending.values()),
                        paused,
                        state["active_reserved"] + uncommitted,
                        0,
                        caps=limits(),
                    )
                    if index is None:
                        break
                    row = queue.pop(index)
                    pending[pool.submit(run_slot, row["logical"], phase, budget, plan)] = row
            if not pending:
                if queue and not STOP.exists():
                    paused = (
                        load(BASE / "route_pauses.json")
                        if (BASE / "route_pauses.json").exists()
                        else {}
                    )
                    if paused and any(r.get("recoverable") for r in paused.values()):
                        time.sleep(5)
                        continue
                    stop(
                        "No admissible pending route/cost reservation; coverage cannot continue safely"
                    )
                break
            finished, _ = wait(pending, timeout=30, return_when=FIRST_COMPLETED)
            for future in finished:
                row = pending.pop(future)
                try:
                    result = future.result()
                    systemic_check(result, streaks)
                    done_n += 1
                except Exception as exc:
                    stop("Dispatcher exception for " + row["logical"] + ": " + str(exc))
            meter.update(list(pending.values()), len(queue))
            save(
                (CAL if phase == "calibration" else PROD) / "progress.json",
                {
                    "at": now(),
                    "phase": phase,
                    "completed_dispatch_items": done_n,
                    "in_flight": len(pending),
                    "queued": len(queue),
                    "active_by_route": {
                        str(j) + "::" + k: sum(
                            r["judge"] == j and r["kind"] == k for r in pending.values()
                        )
                        for j in range(1, 6)
                        for k in ("full", "A_cot", "B_cot")
                    },
                    "active_by_judge": {
                        str(j): sum(r["judge"] == j for r in pending.values()) for j in range(1, 6)
                    },
                    "budget": budget.summary(),
                    "stopped": STOP.exists(),
                    "controller_mode": "persistent_route_isolation_v1",
                },
            )
            if STOP.exists():
                queue.clear()
    meter.update([], len(queue), force=True)
    return not STOP.exists()
