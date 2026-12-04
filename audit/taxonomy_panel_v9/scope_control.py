"""Authorised optional-arm deferral protects P0; scientific requests never change."""

import sqlite3

from accounting import AUTHORITY, CumulativeBudget, completion_gate
from bootstrap import OUT
from common import load, save
from costing import forecast
from preflight import now


def choose(live):
    plan = load(OUT / "shared/plan.json")
    options = []
    selected = None
    with sqlite3.connect(AUTHORITY) as c:
        terminal = {
            r[0]
            for r in c.execute(
                "select logical from attempts where logical like 'v9::%' and (status in ('complete','refused','ambiguous') or (attempt>=2 and charged is not null))"
            )
        }
    previous = (
        load(OUT / "control/effective_scope.json")
        if (OUT / "control/effective_scope.json").exists()
        else {}
    )
    core = {k for k in plan["selected_keys"] if k.startswith("v9::new::original::")}
    core_complete = core <= terminal
    allowed = (
        set(previous["selected"]["keys"])
        if previous.get("plan_hash") == plan["plan_hash"]
        and previous.get("selected")
        and not core_complete
        else None
    )
    for option in plan.get(
        "fallback_scopes", [{"label": "selected", "keys": plan["selected_keys"]}]
    ):
        # Previously executed optional observations remain in exported coverage, never disappear.
        keys = (set(option["keys"]) if allowed is None else set(option["keys"]) & allowed) | (
            terminal & set(plan["selected_keys"])
        )
        cost = forecast(keys, False)
        gate = completion_gate(
            cost["totals"]["conservative_usd"],
            cost["totals"]["expected_usd"],
            CumulativeBudget(AUTHORITY).summary(),
            live,
        )
        options.append({"label": option["label"], "forecast": cost["totals"], "budget_gate": gate})
        if selected is None and gate["pass"]:
            selected = {
                "label": option["label"],
                "keys": sorted(keys),
                "forecast": cost["totals"],
                "budget_gate": gate,
            }
    result = {
        "at": now(),
        "plan_hash": plan["plan_hash"],
        "options": options,
        "selected": selected,
        "P0_preserved": True,
        "priorities": "Defer remaining P2 first, then remaining reduced P1; never drop P0 judge/field/episode.",
    }
    save(OUT / "control/effective_scope.json", result)
    return result
