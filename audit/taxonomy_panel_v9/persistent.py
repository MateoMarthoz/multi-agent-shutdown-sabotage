"""Persistent production-only supervisor. No STOP is ever cleared here."""

import argparse
import contextlib
import json
import math
import signal
import sqlite3
import subprocess
import sys

from accounting import AUTHORITY, CumulativeBudget
from auth_control import now
from bootstrap import CODE, OUT, ROOT
from common import load, save
from lease import controller_lease


def reconcile_orphans():
    """A controller lease proves these reservations have no live local dispatcher."""
    from budget import micro_ceil
    from evidence import validate
    from planning import body_for_slot, slot
    from transport import append, retryable_schema_failure, stop

    budget = CumulativeBudget(AUTHORITY)
    receipts = {}
    for phase in ("calibration", "production"):
        path = OUT / phase / "provider_receipts.jsonl"
        if path.exists():
            for line in path.read_text().splitlines():
                r = json.loads(line)
                identity = (r["logical"], r["attempt"])
                if identity in receipts and receipts[identity]["raw_response"] != r["raw_response"]:
                    raise ValueError(
                        "Conflicting saved provider receipts; no automatic reconciliation"
                    )
                receipts[identity] = r
    with sqlite3.connect(AUTHORITY) as c:
        c.row_factory = sqlite3.Row
        orphaned = [
            dict(r)
            for r in c.execute(
                "select * from attempts where status='reserved' and logical like 'v9::%'"
            )
        ]
    for old in orphaned:
        key, attempt = old["logical"], old["attempt"]
        r = slot(key)
        receipt = receipts.get((key, attempt))
        record = {
            **r,
            "attempt": attempt,
            "phase": old["phase"],
            "physical": bool(old["physical"]),
            "finished": now(),
            "recovered_after_controller_exit": True,
        }
        fields = None
        if not old["physical"]:
            charge, status = 0, "cancelled"
            record["zero_charge_basis"] = (
                "Durable dispatched flag was never set; "
                "network call always follows that transaction"
            )
        elif receipt:
            assert receipt["body_sha256"] == old["fingerprint"], "Receipt identity mismatch"
            record.update(receipt)
            raw = json.loads(receipt["raw_response"])
            usage = raw.get("usage", {})
            cost = usage.get("cost")
            charge = (
                micro_ceil(cost)
                if isinstance(cost, (float, int)) and math.isfinite(cost) and cost >= 0
                else None
            )
            status = "ambiguous" if charge is None else "failed"
            record.update(
                usage=usage, generation_id=raw.get("id"), raw_response=receipt["raw_response"]
            )
            if charge is not None:
                model = load(OUT / "shared/models.json")[r["judge"] - 1]
                if raw.get("provider") not in (None, model["provider_name"]) or raw.get(
                    "model", ""
                ).removeprefix("openrouter/") not in (
                    "",
                    model["model"].removeprefix("openrouter/"),
                ):
                    stop("Recovered receipt route/model identity drift: " + key)
                choice = (raw.get("choices") or [{}])[0]
                message = choice.get("message", {})
                text = message.get("content") or ""
                record.update(raw_text=text, finish_reason=choice.get("finish_reason"))
                if message.get("refusal") or choice.get("finish_reason") == "content_filter":
                    status = "refused"
                elif "error" not in raw:
                    try:
                        parsed = json.loads(text)
                        _, packet = body_for_slot(r)
                        fields = validate(parsed, packet, r["kind"])
                        record["parseable"] = True
                        status = (
                            "failed"
                            if choice.get("finish_reason") == "length"
                            or retryable_schema_failure(parsed, packet, r["kind"])
                            else "complete"
                        )
                        record["valid_fields"] = sum(f["valid"] for f in fields.values())
                        append(
                            OUT / old["phase"] / "votes.jsonl",
                            {
                                "logical": key,
                                "episode_id": r["episode"],
                                "kind": r["kind"],
                                "slot": r["judge"],
                                "attempt": attempt,
                                "phase": old["phase"],
                                "body_sha256": old["fingerprint"],
                                "parsed_response": parsed,
                                "fields": fields,
                                "recovered_from_authoritative_receipt": True,
                            },
                        )
                    except (ValueError, TypeError) as exc:
                        record["parse_error"] = str(exc)
        else:
            charge, status = None, "ambiguous"
            record["error"] = (
                "Controller exited after durable dispatch marker; no authoritative receipt; "
                "full reservation held, no resend"
            )
        budget.settle(key, attempt, charge, status)
        record.update(status=status, charged_micro_usd=charge)
        append(OUT / old["phase"] / "calls.jsonl", record)
        append(OUT / old["phase"] / "cost_ledger.jsonl", record)
        append(OUT / "control/authentication_resume/orphan_reconciliation.jsonl", record)
    if budget.summary()["uncertain_liability"] >= 15_000_000:
        stop("Ambiguous liability ceiling after crash recovery")


def worker():
    p = argparse.ArgumentParser()
    p.add_argument("--execute", action="store_true")
    p.add_argument("--worker", action="store_true")
    args = p.parse_args()
    if not args.execute:
        print("No execution: explicit --execute required")
        return
    from control_workflow import execute
    from transport import STOP, stop

    with controller_lease(OUT / "controller.lock"):
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(
                sig,
                lambda signum, frame: stop("Manual persistent controller signal " + str(signum)),
            )
        save(
            OUT / "control/authentication_resume/daemon_state.json",
            {
                "started": now(),
                "pid": __import__("os").getpid(),
                "mode": "production_only",
                "no_calibration": True,
                "scientific_version": "v9.0",
            },
        )
        authority = load(OUT / "control/authentication_resume/production_only.json")
        if (
            not authority.get("authorised")
            or authority.get("plan_hash") != load(OUT / "shared/plan.json")["plan_hash"]
        ):
            raise ValueError("No matching production-only resume authority")
        try:
            reconcile_orphans()
            if not STOP.exists():
                execute()
        except Exception as exc:
            stop("Persistent operational exception: " + type(exc).__name__ + ": " + str(exc))
            save(
                OUT / "status.json",
                {"status": "PARTIAL_PRODUCTION_STOPPED", "at": now(), "blocker": STOP.read_text()},
            )
        stop("Persistent production execution concluded; final export barrier")
        save(
            OUT / "control/authentication_resume/daemon_execution_end.json",
            {
                "at": now(),
                "stop": STOP.read_text(),
                "no_further_paid_calls": True,
            },
        )
        # The supervisor owns final packaging, including forced deadline drain.


def main():
    import os
    import time

    from runtime_ops import CUTOFF, HARD_EXPORT
    from transport import STOP, stop

    if "--worker" in sys.argv:
        return worker()
    if "--execute" not in sys.argv:
        print("No execution; explicit --execute required")
        return
    child = subprocess.Popen(
        [sys.executable, str(CODE / "persistent.py"), "--execute", "--worker"], cwd=ROOT
    )

    def manual_signal(signum, frame):
        stop("Manual persistent supervisor signal " + str(signum))
        if child.poll() is None:
            child.send_signal(signal.SIGTERM)

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, manual_signal)
    save(
        OUT / "control/authentication_resume/supervisor.json",
        {
            "pid": os.getpid(),
            "worker_pid": child.pid,
            "started": now(),
            "cutoff_utc": "2026-12-03T07:45:00Z",
            "forced_drain_utc": "2026-12-03T07:50:00Z",
            "hard_export_utc": "2026-12-03T08:00:00Z",
        },
    )
    while child.poll() is None:
        if time.time() >= CUTOFF:
            stop("Deadline07:45 GMT drain cutoff; mandatory export before08:00")
            child.send_signal(signal.SIGTERM)
            try:
                child.wait(timeout=max(1, HARD_EXPORT - time.time()))
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            break
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=min(30, max(1, CUTOFF - time.time())))
    if child.returncode and not STOP.exists():
        stop("Persistent worker exited unexpectedly: " + str(child.returncode))
    with controller_lease(OUT / "controller.lock"):
        reconcile_orphans()
        if STOP.exists() and load(OUT / "status.json").get("status") != "COMPLETE":
            save(
                OUT / "status.json",
                {
                    **load(OUT / "status.json"),
                    "status": "PARTIAL_PRODUCTION_STOPPED",
                    "at": now(),
                    "blocker": STOP.read_text(),
                },
            )
        stop("Persistent supervisor final export barrier; no further paid dispatch")
        save(
            OUT / "control/authentication_resume/daemon_execution_end.json",
            {
                "at": now(),
                "stop": STOP.read_text(),
                "worker_exit": child.returncode,
                "no_further_paid_calls": True,
            },
        )
        for command in (
            [sys.executable, str(CODE / "export.py")],
            [sys.executable, str(OUT / "control/export_supplement/enrich_export.py")],
        ):
            subprocess.run(command, cwd=ROOT, check=True)
        save(
            OUT / "control/authentication_resume/daemon_state.json",
            {
                "finished": now(),
                "status": load(OUT / "status.json")["status"],
                "zip": str(ROOT.parent / "shutdown_taxonomy_v9_production_review.zip"),
                "new_paid_dispatch_prohibited": True,
            },
        )


if __name__ == "__main__":
    main()
