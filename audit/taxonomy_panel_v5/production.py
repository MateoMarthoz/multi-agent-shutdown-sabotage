"""Automatic 50-episode ordered batches only under a matching live successful gate."""

import sqlite3
import time

from budget import Budget
from common import BASE, PROD, SHARED, dumps, jsonl, load, rows, save
from control_v6 import coverage, monitor_batch
from diagnostics import effective_votes, report, required_validity
from forecast import estimate
from gates import budget_gate, route_refresh
from plan import slot
from preflight import balance, now
from runner import STOP, dispatch, frozen, production_permission, stop


def execute(explicit=False, workers=5):
    plan = frozen()
    b = Budget(BASE / "budget.sqlite3")
    gate = load(BASE / "launch_gate.json")
    production_permission(explicit, gate, plan["plan_hash"], balance()["remaining_usd"], b)
    # Every response is linked, never copied as another panel member or charged again.
    reuse = []
    for key, v in effective_votes("calibration").items():
        r = slot(key)
        if v["body_sha256"] != r["fingerprint"]:
            raise ValueError("Exact reuse fingerprint mismatch")
        reuse.append(
            {
                "logical": key,
                "source": "calibration/votes.jsonl",
                "source_attempts": v["attempt_numbers"],
                "field_attempts": v["field_attempt"],
                "fingerprint": r["fingerprint"],
                "no_new_charge": True,
            }
        )
    jsonl(PROD / "reused_slots.jsonl", reuse)
    order = load(SHARED / "batch_order.json")["batches"]
    snapshots = rows(PROD / "batch_snapshots.jsonl")
    finished = {r["batch"] for r in snapshots if r.get("dispatch_finished")}
    from runner import append

    for n, ids in enumerate(order, 1):
        if n in finished:
            continue
        if STOP.exists():
            break
        current = estimate()
        live = balance()
        bg = budget_gate(current, b.summary(), live["remaining_usd"])
        routes = route_refresh(plan)
        if not bg["pass"] or not routes["pass"]:
            stop("Rolling pre-batch forecast/route gate failed")
            break
        with sqlite3.connect(SHARED / "slots.sqlite3") as db:
            keys = [
                r[0]
                for id_ in ids
                for r in db.execute(
                    "SELECT logical FROM slots WHERE episode=? ORDER BY slot,kind", (id_,)
                )
            ]
        before = b.summary()
        start = time.monotonic()
        ok = dispatch(keys, "production", workers)
        v = effective_votes("production")
        quality = required_validity([slot(k) for k in keys], v)
        monitoring = monitor_batch(n, ids, v, quality)
        forecast = estimate()
        live = balance()
        bg = budget_gate(forecast, b.summary(), live["remaining_usd"])
        calls = [c for c in rows(PROD / "calls.jsonl") if c["episode"] in set(ids)]
        truncations = sum(c.get("finish_reason") == "length" for c in calls)
        snapshot = {
            "at": now(),
            "batch": n,
            "episodes": ids,
            "dispatch_finished": ok,
            "seconds": time.monotonic() - start,
            "physical_attempts": len(calls),
            "before": before,
            "budget": b.summary(),
            "quality": {k: v for k, v in quality.items() if k != "details"},
            "forecast": forecast["totals"],
            "live_allowance": live,
            "budget_gate": bg,
            "truncations": truncations,
            "panel_monitoring": monitoring,
            "remaining_slots": forecast["remaining_logical_slots"],
        }
        append(PROD / "batch_snapshots.jsonl", snapshot)
        save(PROD / "latest_batch.json", snapshot)
        print(
            dumps(
                {
                    "batch": n,
                    "episodes_completed": n * 50,
                    "physical_attempts": len(calls),
                    "charged_usd": b.summary()["charged"] / 1e6,
                    "remaining_conservative": forecast["totals"]["conservative_usd"],
                }
            ),
            flush=True,
        )
        if not ok:
            break
        if (
            quality["valid_rate"] < 0.9
            or quality["usable_rate"] < 0.95
            or truncations >= 3
            or not bg["pass"]
        ):
            stop("Rolling batch quality/completion forecast failed")
            break
        # Start bounded; increase only after observed stable accounting/throttling, never alter per-call settings.
        if n == 1 and not truncations and not any(c.get("http_status") == 429 for c in calls):
            workers = min(10, max(workers, 8))
    final_coverage = coverage()
    if not STOP.exists() and final_coverage["terminal_slots"] != final_coverage["intended_slots"]:
        stop("Incomplete frozen-plan terminal coverage")
    save(PROD / "coverage.json", final_coverage)
    report("production")
    save(
        PROD / "execution_status.json",
        {
            "at": now(),
            "status": "PARTIAL_PRODUCTION_STOPPED" if STOP.exists() else "COMPLETE",
            "coverage": final_coverage,
            "batches_with_dispatch": len(rows(PROD / "batch_snapshots.jsonl")),
            "budget": b.summary(),
            "no_adjudication_calls": True,
            "no_actor_calls": True,
        },
    )
