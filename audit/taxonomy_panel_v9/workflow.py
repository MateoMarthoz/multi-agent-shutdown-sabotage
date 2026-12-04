"""Explicit v9 execute: offline gates, bounded final calibration, conditional production."""

import argparse
import json
import shutil
import sqlite3
import time
from collections import Counter

from accounting import AUTHORITY, EXPECTED_STOP, CumulativeBudget, completion_gate
from auth_control import balance, now
from bootstrap import CODE, OLD, OUT, ROOT
from common import dumps, load, save, sha
from costing import forecast
from monitor import report
from planning import body_for_slot


def selected_keys():
    return load(OUT / "shared/plan.json")["selected_keys"]


def verify():
    shared = OUT / "shared"
    integrity = load(shared / "integrity.json")
    assert integrity["pass"]
    assert integrity["episodes"] == 1500
    assert integrity["original_cot_matched"] == 2695
    assert integrity["extended_cot_matched"] == 2695
    inv = load(shared / "inventory.json")
    assert len({r["input_id"] for r in inv}) == 1500
    assert Counter(r["model"] for r in inv) == {
        "deepseek-v4-flash": 500,
        "glm-5-2": 500,
        "minimax-m3": 500,
    }
    assert len(Counter((r["model"], r["condition"]) for r in inv)) == 15
    assert set(Counter((r["model"], r["condition"]) for r in inv).values()) == {100}
    with sqlite3.connect(shared / "slots.sqlite3") as c:
        c.row_factory = sqlite3.Row
        slots = [dict(r) for r in c.execute("select * from slots")]
    assert sum(r["horizon"] == "original" and r["arm"] == "new" for r in slots) == 20975
    for i, r in enumerate(slots):
        body, p = body_for_slot(r)
        assert sha(dumps(body)) == r["fingerprint"]
        if r["arm"] != "new":
            continue
        if r["kind"] != "full":
            assert set(p) == {"schema_version", "setting", "reasoning", "sources"}
            assert set(__import__("scientific").requested(p, r["kind"])) == {"vea"}
        else:
            assert not set(p) & {"scores", "old_labels", "selection", "condition", "model"}
        if i % 10000 == 0:
            print("Verified request fingerprints", i, flush=True)
    baseline = load(OUT / "control/baseline/identity.json")
    for rel, h in baseline["files"].items():
        assert sha((OUT / "control/baseline" / rel).read_bytes()) == h
    # Historical scientific source and all historical output input identities remain unchanged.
    for p in (OUT / "control/baseline/implementation").glob("*"):
        if p.is_file():
            assert sha((ROOT / "audit/taxonomy_panel_v5" / p.name).read_bytes()) == sha(
                p.read_bytes()
            )
    oldfreeze = load(OLD / "shared/freeze.json")
    for name, h in oldfreeze["shared_files"].items():
        assert sha((OLD / "shared" / name).read_bytes()) == h
    b = CumulativeBudget(AUTHORITY).summary()
    assert b["cap"] == 400000000
    assert b["protected"] == 75000000
    assert b["prior_hold"] == 173655
    assert b["held"] >= 133255
    result = {
        "pass": True,
        "at": now(),
        "original_episodes": 1500,
        "original_cot_parity": 2695,
        "extended_cot_parity": 2695,
        "request_fingerprints_reconstructed": len(slots),
        "original_core_slots": 20975,
        "historical_scientific_files_unchanged": True,
        "historical_freeze_unchanged": True,
        "cumulative_budget_authority": str(AUTHORITY),
        "no_actor_code_executed": True,
    }
    save(OUT / "control/offline_integrity.json", result)
    return result


def freeze():
    shared = OUT / "shared"
    plan = load(shared / "plan.json")
    files = {}
    for p in CODE.glob("*"):
        if p.is_file() and not p.name.startswith("test_"):
            files["code/" + p.name] = sha(p.read_bytes())
    for name in (
        "plan.json",
        "models.json",
        "slot_manifest.jsonl.gz",
        "canonical_packets.jsonl.gz",
        "enums.json",
        "mappings.json",
        "selection.json",
        "original_comparator_requests.jsonl.gz",
        "original_technical_requests.jsonl.gz",
        "exact_aliases.json",
    ):
        files["shared/" + name] = sha((shared / name).read_bytes())
    record = {
        "version": "v9",
        "at": now(),
        "plan_hash": plan["plan_hash"],
        "files": files,
        "scientific_configuration": "v9.0",
        "historical_plan_hash": load(OLD / "shared/plan.json")["plan_hash"],
    }
    if (shared / "freeze_v9_2.json").exists():
        assert load(shared / "freeze_v9_2.json")["files"] == files
    else:
        save(shared / "freeze_v9_2.json", record)
    return record


def transition():
    dst = OUT / "control/stop_transition.json"
    if dst.exists():
        assert load(dst)["authorised"]
        return
    path = OLD / "STOP"
    assert path.read_text() == EXPECTED_STOP, "Different/manual STOP; cannot retire"
    assert load(OUT / "control/offline_integrity.json")["pass"]
    assert load(OUT / "control/offline_tests.json")["pass"]
    assert load(OUT / "control/fresh_routes.json")["pass"]
    assert (OUT / "shared/freeze.json").exists()
    archived = OUT / "control/retired_v6_STOP"
    shutil.copy2(path, archived)
    result = {
        "at": now(),
        "authorised": True,
        "authority": "User V9 lean final sections0,9,10; only known bounded v6 Mistral ambiguity STOP retired; holds preserved; no waiver of manual/integrity/budget STOP",
        "old_stop": EXPECTED_STOP,
        "old_stop_sha256": sha(path.read_bytes()),
        "old_stat": {"mtime_ns": path.stat().st_mtime_ns, "size": path.stat().st_size},
        "known_slot": "p-6320a48a9298a449__full__4",
        "generation_id": "gen-1796205787-jrUEAn55kTOqamqNr7MP",
        "new_policy": "quarantine unknown slot, keep full hold, no resend; total liability ceiling$5; pause repeated route/type; all hard gates retained",
        "budget_before": CumulativeBudget(AUTHORITY).summary(),
    }
    # Verify immediately before removing ONLY this file; history remains immutable.
    assert path.read_text() == EXPECTED_STOP
    path.unlink()
    save(dst, result)


def routes():
    import subprocess

    import httpx

    load(OUT / "control/live_preflight.json")
    models = load(OUT / "shared/models.json")
    raw = subprocess.check_output(["hawk", "models", "-v"], text=True)
    available = {
        d["name"]
        for line in raw.splitlines()
        if line.startswith("{")
        for d in [json.loads(line)]
        if d.get("provider") == "openrouter" and not d.get("dead")
    }
    checks = []
    selected = set(load(OUT / "shared/plan.json")["selected_keys"])
    bounds = {m["slot"]: 0 for m in models}
    with sqlite3.connect(OUT / "shared/slots.sqlite3") as c:
        for logical, judge, bound in c.execute("select logical,judge,input_bound from slots"):
            if logical in selected:
                bounds[judge] = max(bounds[judge], bound)
    for m in models:
        res = httpx.get(
            "https://openrouter.ai/api/v1/models/"
            + m["model"].removeprefix("openrouter/")
            + "/endpoints",
            timeout=45,
        )
        res.raise_for_status()
        e = next(x for x in res.json()["data"]["endpoints"] if x["tag"] == m["provider_tag"])
        variants = [e["pricing"], *e["pricing"].get("overrides", [])]
        ip = (
            max(
                float(v[k])
                for v in variants
                for k in ("prompt", "input_cache_read", "input_cache_write", "input_cache_write_1h")
                if k in v
            )
            * 1e6
        )
        op = (
            max(
                float(v[k])
                for v in variants
                for k in ("completion", "internal_reasoning")
                if k in v
            )
            * 1e6
        )
        maximum = bounds[m["slot"]]
        output = max(m["output_caps"].values())
        supported = {"max_tokens", "response_format", "reasoning"} <= set(e["supported_parameters"])
        ok = (
            m["model"] in available
            and e["provider_name"] == m["provider_name"]
            and ip <= m["max_input_usd_per_million"] + 1e-9
            and op <= m["max_output_usd_per_million"] + 1e-9
            and maximum <= (e.get("max_prompt_tokens") or e["context_length"])
            and maximum + output <= e["context_length"]
            and output <= (e.get("max_completion_tokens") or output)
            and supported
        )
        checks.append(
            {
                "judge": m["slot"],
                "model": m["model"],
                "route": m["provider_tag"],
                "pass": ok,
                "live_endpoint": e,
                "max_P0_input_bound": maximum,
                "max_input_price": ip,
                "max_output_price": op,
            }
        )
    live = balance(force=True)
    state = CumulativeBudget(AUTHORITY).summary()
    external = state["start"] - int(live["remaining_usd"] * 1e6) - state["charged"] - state["held"]
    result = {
        "at": now(),
        "pass": all(r["pass"] for r in checks) and external <= 10000,
        "checks": checks,
        "live_allowance": live,
        "budget": state,
        "unexpected_debit_micro": external,
        "same_account": True,
        "identity_verification": "preflight.headers verifies original authenticated principal hash before returning bearer; no credentials saved",
        "funded_wallet_independently_verified": False,
    }
    save(OUT / "control/fresh_routes.json", result)
    return result


def launch_gate():
    plan = load(OUT / "shared/plan.json")
    from revalidate_calibration import main as revalidate

    revalidate()
    cal = report(plan["calibration_keys"], "calibration")
    live = routes()
    from scope_control import choose

    scope = choose(live["live_allowance"]["remaining_usd"])
    keys = set(scope["selected"]["keys"]) if scope["selected"] else set(plan["selected_keys"])
    cost = forecast(keys)
    state = CumulativeBudget(AUTHORITY).summary()
    budget = completion_gate(
        cost["totals"]["conservative_usd"],
        cost["totals"]["expected_usd"],
        state,
        live["live_allowance"]["remaining_usd"],
    )
    gates = {
        "integrity": load(OUT / "control/offline_integrity.json")["pass"],
        "offline_tests": load(OUT / "control/offline_tests.json")["pass"],
        "routes_billing": live["pass"],
        "calibration_complete": cal["terminal_slots"] == len(plan["calibration_keys"]),
        "aggregate_usable": cal["usable_rate"] >= 0.9,
        "aggregate_primary_resolution": cal["primary_resolution_rate"] >= 0.8,
        "budget": budget["pass"],
        "no_hard_STOP": not (OLD / "STOP").exists(),
        "no_paused_route": not (OUT / "route_pauses.json").exists(),
    }
    result = {
        "at": now(),
        "epoch": time.time(),
        "plan_hash": plan["plan_hash"],
        "version": "v9.0",
        "gates": gates,
        "all_pass": all(gates.values()),
        "calibration": cal,
        "budget": budget,
        "forecast": cost["totals"],
        "Qwen_individual_field_veto": False,
        "historical_Qwen_waiver_not_reused": True,
        "active_keys": sorted(keys),
        "effective_scope": scope,
    }
    save(OUT / "launch_gate.json", result)
    return result


def execute():
    for d in ("calibration", "production"):
        (OUT / d).mkdir(parents=True, exist_ok=True)
    verify()
    routes()
    freeze()
    transition()
    plan = load(OUT / "shared/plan.json")
    from transport import dispatch, production_permission

    # Calibrated reuse never redispatches a terminal/held key; no broad extra pilot.
    if (OUT / "control/authentication_resume/production_only.json").exists():
        with sqlite3.connect(AUTHORITY) as c:
            terminal = {
                r[0]
                for r in c.execute(
                    "select logical from attempts where status in ('complete','refused','ambiguous') "
                    "or (attempt>=2 and charged is not null)"
                )
            }
        assert set(plan["calibration_keys"]) <= terminal, (
            "Calibration identity/completeness changed"
        )
    else:
        dispatch(plan["calibration_original_keys"], "calibration", 5)
        if not (OLD / "STOP").exists():
            dispatch(plan["calibration_extended_keys"], "calibration", 5)
    gate = launch_gate()
    if not gate["all_pass"]:
        save(
            OUT / "status.json",
            {
                "status": "PARTIAL_PRODUCTION_STOPPED"
                if (OUT / "production/calls.jsonl").exists()
                else "BLOCKED_BEFORE_PRODUCTION",
                "blockers": [k for k, v in gate["gates"].items() if not v],
                "at": now(),
            },
        )
        return
    b = CumulativeBudget(AUTHORITY)
    production_permission(True, gate, plan["plan_hash"], balance()["remaining_usd"], b)
    keys = set(gate["active_keys"])
    # Pipeline route-local FIFO queues across the unchanged thirty frozen 50-episode batches.
    # The rolling guard checks live prices/budget every five minutes; scientific slot order
    # within each route remains frozen and no optional paid slots precede P0 completion.
    with sqlite3.connect(OUT / "shared/slots.sqlite3") as c:
        corekeys = [
            r[0]
            for r in c.execute(
                "select logical from slots where priority='P0' order by batch,episode,kind,judge"
            )
            if r[0] in keys
        ]
    successful = dispatch(corekeys, "production", 100)
    if successful:
        from throughput import Monitor

        if not Monitor(corekeys).guard():
            from transport import stop

            stop("Final P0 aggregate operational/budget gate failed")
            successful = False
    # Deferred arms can run only after all P0 terminal coverage is secured.
    if successful:
        from secondary import finish_deferred

        keys, successful = finish_deferred(keys, plan)
    final = report(keys, "production")
    save(
        OUT / "status.json",
        {
            "status": "COMPLETE"
            if successful and final["terminal_slots"] == len(keys)
            else "PARTIAL_PRODUCTION_STOPPED",
            "at": now(),
            "coverage": final,
            "blocker": (OLD / "STOP").read_text()
            if (OLD / "STOP").exists()
            else "nonterminal planned coverage"
            if final["terminal_slots"] < len(keys)
            else None,
        },
    )


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--execute", action="store_true")
    p.add_argument("--verify-only", action="store_true")
    args = p.parse_args()
    if args.verify_only:
        verify()
    elif args.execute:
        from lease import controller_lease

        with controller_lease(OUT / "controller.lock"):
            execute()
    else:
        print("Dry run. Explicit --execute required; no paid request dispatched.")


if __name__ == "__main__":
    main()
