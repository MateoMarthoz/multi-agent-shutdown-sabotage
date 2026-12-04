"""Bounded pilot only; independent requests; immutable bodies; no actor execution."""

import argparse
import math
import os
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import UTC, datetime

import httpx
from common import CODE, OUT, Ledger, dumps, load, rows, save, sha, validate
from preflight import GATEWAY, balance, headers

LOCK = threading.Lock()
HALT = threading.Event()
CAP = 35_000_000


def now():
    return datetime.now(UTC).isoformat()


def append(name, data):
    with LOCK, (OUT / name).open("a") as f:
        f.write(dumps(data) + "\n")
        f.flush()
        os.fsync(f.fileno())


def stopped():
    return HALT.is_set() or (OUT / "STOP").exists()


def run_one(r, packets, plan, ledger):
    if stopped():
        return {"status": "stopped"}
    body = load(OUT / r["body_path"])
    assert sha(dumps(body)) == r["body_sha256"]
    key = r["logical_key"]
    with ledger.connect() as c:
        previous = c.execute("SELECT status FROM attempts WHERE logical=?", (key,)).fetchall()
    if any(x[0] == "complete" for x in previous):
        return {"status": "already_complete"}
    if any(x[0] in {"reserved", "ambiguous"} for x in previous):
        return {"status": "ambiguous_not_redispatched"}
    if any(
        c.get("finish_reason") == "content_filter"
        for c in rows(OUT / "judge_calls.jsonl")
        if c["logical_key"] == key
    ):
        return {"status": "refused_not_retried"}
    if len(previous) >= 2:
        return {"status": "retry_exhausted"}
    # Serialize refresh+reserve across local workers. Refresh every paid dispatch.
    with LOCK:
        allowance = balance()
        with ledger.connect() as c:
            charged, unresolved = c.execute(
                "SELECT COALESCE(SUM(charged),0), COALESCE(SUM(CASE WHEN charged IS NULL THEN reserved ELSE 0 END),0) FROM attempts"
            ).fetchone()
        delta = plan["allowance_before"]["remaining_usd"] - allowance["remaining_usd"]
        if delta > (charged + unresolved) / 1e6 + 0.05:
            HALT.set()
            raise ValueError("Unexpected shared-allowance debit")
        try:
            attempt = ledger.reserve(
                key,
                r.get("budget_identity_sha256", r["body_sha256"]),
                r["reserved_micro_usd"],
                min(CAP, charged + int(allowance["remaining_usd"] * 1e6)),
            )
        except ValueError:
            HALT.set()
            raise
    if attempt is None:
        return {"status": "already_complete"}
    record = {
        **r,
        "attempt": attempt,
        "started": now(),
        "allowance_before": allowance,
        "status": "in_flight",
    }
    append("cost_ledger.jsonl", record)
    response = None
    try:
        with httpx.Client(
            timeout=httpx.Timeout(240, connect=30), transport=httpx.HTTPTransport(retries=0)
        ) as c:
            response = c.post(GATEWAY, headers=headers(), content=dumps(body).encode())
        record.update(http_status=response.status_code, raw_response=response.text)
        if response.status_code >= 400:
            charge = 0 if 400 <= response.status_code < 500 else None
            ledger.settle(key, attempt, charge)
            record.update(status="api_error", charged_micro_usd=charge)
        else:
            receipt = response.json()
            usage = receipt.get("usage", {})
            cost = usage.get("cost")
            charge = math.ceil(float(cost) * 1e6) if isinstance(cost, (int, float)) else None
            choices = receipt.get("choices") or []
            choice = choices[0] if choices else {}
            text = choice.get("message", {}).get("content") or ""
            finish = choice.get("finish_reason")
            record.update(
                usage=usage,
                charged_micro_usd=charge,
                served_model=receipt.get("model"),
                served_provider=receipt.get("provider"),
                generation_id=receipt.get("id"),
                raw_text=text,
                finish_reason=finish,
            )
            complete = False
            try:
                parsed = __import__("json").loads(text)
                fields = validate(parsed, packets[(r["episode_id"], r["kind"])], r["kind"])
                complete = finish not in {"length", "content_filter"}
                record["status"] = (
                    "complete" if all(x["valid"] for x in fields.values()) else "field_errors"
                )
                # Truncated fields cannot become official votes, preserve parsed values for diagnosis.
                if not complete:
                    for f in fields.values():
                        f.update(
                            valid=False, label=None, errors=f["errors"] + ["incomplete_response"]
                        )
                append(
                    "judge_votes.jsonl",
                    {**r, "attempt": attempt, "parsed_response": parsed, "fields": fields},
                )
                record["valid_fields"] = sum(f["valid"] for f in fields.values())
            except (ValueError, TypeError) as e:
                record.update(status="parse_error", parse_error=str(e))
            ledger.settle(key, attempt, charge, complete=complete)
            model = plan["models"][r["slot"] - 1]
            if record.get("served_provider") != model["provider_name"]:
                record["provider_name_discrepancy"] = True
            if charge is None:
                HALT.set()
                (OUT / "STOP").write_text(
                    "Missing usage/cost receipt; reconcile before new dispatch.\n", encoding="utf-8"
                )
    except Exception as e:
        record.update(status="transport_or_validation_error", error=type(e).__name__ + ":" + str(e))
        # Keep ambiguous reservation. Do not auto redispatch unknown-charge requests.
        HALT.set()
        (OUT / "STOP").write_text(
            "Ambiguous transport or receipt; reconcile before new dispatch.\n", encoding="utf-8"
        )
    record["finished"] = now()
    append("judge_calls.jsonl", record)
    append("cost_ledger.jsonl", record)
    if record["status"] not in {"complete", "field_errors"}:
        append(
            "errors.jsonl",
            {k: v for k, v in record.items() if k not in {"raw_text", "raw_response"}},
        )
    print(
        dumps(
            {
                k: record.get(k)
                for k in (
                    "logical_key",
                    "status",
                    "valid_fields",
                    "charged_micro_usd",
                    "http_status",
                    "finish_reason",
                )
            }
        ),
        flush=True,
    )
    return record


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--pilot", required=True, action="store_true")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--smoke-only", action="store_true")
    parser.add_argument("--workers", type=int, choices=range(1, 6), default=5)
    parser.add_argument("--skip-slot", type=int, choices=range(1, 6), action="append", default=[])
    parser.add_argument(
        "--only-kind", choices=["full", "A_cot", "B_cot"], action="append", default=[]
    )
    args = parser.parse_args()
    plan = load(OUT / "paid_plan.json")
    assert plan["scope"] == "pilot"
    assert plan["episode_count"] == 30
    assert len(plan["requests"]) == 420
    assert len({r["episode_id"] for r in plan["requests"]}) == 30
    assert plan["hard_local_cap_usd"] == 35
    assert all(
        sha((CODE / name).read_bytes()) == digest for name, digest in plan["rubric_hashes"].items()
    )
    assert all(sha(dumps(load(OUT / r["body_path"]))) == r["body_sha256"] for r in plan["requests"])
    if not args.execute:
        print("Frozen plan verified; no dispatch without --execute")
        return
    packets = {(p["episode_id"], "full"): p for p in rows(OUT / "pilot_full_packets.jsonl")}
    packets.update(
        {(p["episode_id"], p["kind"]): p["packet"] for p in rows(OUT / "pilot_cot_packets.jsonl")}
    )
    ledger = Ledger(OUT / "paid_ledger.sqlite3", cap=CAP)
    smoke = [r for r in plan["requests"] if r["episode_id"] == plan["smoke_episode"]]
    assert len(smoke) == 15
    for r in smoke:
        if stopped():
            break
        result = run_one(r, packets, plan, ledger)
        if result["status"] not in {"complete", "field_errors", "already_complete"}:
            save(
                OUT / "progress.json",
                {
                    "status": "SMOKE_STOPPED",
                    "logical_key": r["logical_key"],
                    "result": result["status"],
                },
            )
            return
    # Require smoke checks, not perfect semantic evidence compliance.
    smoke_calls = {
        r["logical_key"]: r
        for r in rows(OUT / "judge_calls.jsonl")
        if r["logical_key"] in {x["logical_key"] for x in smoke}
    }
    assert len(smoke_calls) == 15
    assert all(
        r.get("usage")
        and r.get("charged_micro_usd") is not None
        and r.get("finish_reason") not in {"length", "content_filter"}
        for r in smoke_calls.values()
    )
    assert all(not r.get("provider_name_discrepancy") for r in smoke_calls.values()), (
        "Inspect route discrepancy before continuing"
    )
    save(
        OUT / "smoke_check.json",
        {
            "status": "PASS",
            "logical_calls": 15,
            "episode_id": plan["smoke_episode"],
            "field_local_errors_preserved": True,
            "valid_fields": {k: v.get("valid_fields") for k, v in smoke_calls.items()},
        },
    )
    if args.smoke_only:
        return
    todo = iter(
        r
        for r in plan["requests"]
        if r["episode_id"] != plan["smoke_episode"]
        and r["slot"] not in args.skip_slot
        and (not args.only_kind or r["kind"] in args.only_kind)
    )
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        pending, exhausted = set(), False
        while pending or not exhausted:
            while len(pending) < args.workers and not exhausted and not stopped():
                r = next(todo, None)
                if r is None:
                    exhausted = True
                else:
                    pending.add(pool.submit(run_one, r, packets, plan, ledger))
            if not pending:
                break
            done, pending = wait(pending, timeout=30, return_when=FIRST_COMPLETED)
            for f in done:
                try:
                    f.result()
                except Exception as e:
                    HALT.set()
                    append("errors.jsonl", {"stage": "dispatch", "error": str(e)})
            save(
                OUT / "progress.json",
                {
                    "status": "RUNNING" if not stopped() else "STOPPED",
                    "in_flight": len(pending),
                    "updated": now(),
                },
            )
            if stopped():
                exhausted = True
    save(OUT / "balance_after.json", {"verified_at": now(), **balance()})
    save(
        OUT / "progress.json",
        {"status": "STOPPED" if stopped() else "FINISHED_DISPATCH", "updated": now()},
    )


if __name__ == "__main__":
    main()
