"""Complete presampled deferred arms only after P0 coverage, using the same gates/ledger."""

import sqlite3

from accounting import AUTHORITY, CumulativeBudget, completion_gate
from bootstrap import OLD, OUT
from common import save
from costing import forecast
from monitor import records, report
from preflight import now


def finish_deferred(keys, plan):
    from control_workflow import launch_gate, routes
    from scope_control import choose
    from transport import dispatch, production_permission, stop

    budget = CumulativeBudget(AUTHORITY)
    with sqlite3.connect(AUTHORITY) as c:
        terminal = {
            r[0]
            for r in c.execute(
                "select logical from attempts where status in ('complete','refused','ambiguous') or (attempt>=2 and charged is not null)"
            )
        }
    core = {k for k in plan["selected_keys"] if k.startswith("v9::new::original::")}
    if not core <= terminal or (OLD / "STOP").exists():
        return keys, False
    import time

    from runtime_ops import TARGET

    # Do not threaten the core deadline buffer with optional work. Reconsider the
    # frozen comparator only after P0, using actual measured per-route service time.
    if time.time() >= TARGET - 3600:
        save(
            OUT / "production/optional_time_deferral.json",
            {
                "at": now(),
                "reason": "Less than one hour before06:00 target; optional work deferred",
            },
        )
        return keys, True
    live = routes()
    scope = choose(live["live_allowance"]["remaining_usd"])
    if not scope["selected"] or not live["pass"]:
        return keys, True
    active = set(scope["selected"]["keys"])
    pending = active - terminal
    if not pending:
        return active, True
    # Fresh production-only budget/route gate, same scientific manifest and completed calibration.
    gate = launch_gate()
    if not gate["all_pass"]:
        return keys, True
    production_permission(
        True, gate, plan["plan_hash"], live["live_allowance"]["remaining_usd"], budget
    )
    save(
        OUT / "production/deferred_authority.json",
        {
            "at": now(),
            "core_terminal": len(core),
            "pending_presampled_optional_slots": len(pending),
            "no_new_sample": True,
            "scope": scope,
            "plan_hash": plan["plan_hash"],
        },
    )
    for batch in range(1, 31):
        with sqlite3.connect(OUT / "shared/slots.sqlite3") as c:
            batchkeys = [
                r[0]
                for r in c.execute(
                    "select logical from slots where batch=? order by episode,kind,judge", (batch,)
                )
                if r[0] in pending
            ]
        if not batchkeys:
            continue
        if (OLD / "STOP").exists() or not dispatch(batchkeys, "production", 100):
            return active, False
        metrics = report(batchkeys, "deferred_batch_current")
        cost = forecast(active)
        live = routes()
        guard = completion_gate(
            cost["totals"]["conservative_usd"],
            cost["totals"]["expected_usd"],
            budget.summary(),
            live["live_allowance"]["remaining_usd"],
        )
        allcalls = records()[0]
        truncated = sum(
            r["logical"] in batchkeys and r.get("finish_reason") == "length" for r in allcalls
        )
        snapshot = {
            "at": now(),
            "batch": batch,
            "metrics": metrics,
            "forecast": cost["totals"],
            "budget": guard,
            "truncations": truncated,
            "routes": live["pass"],
        }
        save(OUT / "production" / f"deferred_batch_{batch:02d}.json", snapshot)
        if (
            not guard["pass"]
            or not live["pass"]
            or metrics["usable_rate"] < 0.90
            or (OUT / "route_pauses.json").exists()
        ):
            stop("Deferred arm aggregate operational/budget gate failed")
            return active, False
    return active, True
