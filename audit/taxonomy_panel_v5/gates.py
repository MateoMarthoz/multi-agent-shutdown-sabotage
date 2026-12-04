"""Observed fail-closed launch criteria, never agreement-as-accuracy optimisation."""

import time

from budget import Budget, micro_floor
from common import BASE, SHARED, dumps, load, save
from control_v6 import qwen_exception
from diagnostics import all_calls, calibration_metrics
from forecast import estimate
from preflight import balance, now


def route_refresh(plan):
    import httpx

    evidence = []
    with httpx.Client(timeout=45) as c:
        for m in plan["models"]:
            r = c.get(
                "https://openrouter.ai/api/v1/models/"
                + m["model"].removeprefix("openrouter/")
                + "/endpoints"
            )
            r.raise_for_status()
            ep = next(e for e in r.json()["data"]["endpoints"] if e["tag"] == m["provider_tag"])
            variants = [ep["pricing"], *ep["pricing"].get("overrides", [])]
            ip = (
                max(
                    float(v[k])
                    for v in variants
                    for k in (
                        "prompt",
                        "input_cache_read",
                        "input_cache_write",
                        "input_cache_write_1h",
                    )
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
            passed = (
                ip <= m["max_input_usd_per_million"] + 1e-9
                and op <= m["max_output_usd_per_million"] + 1e-9
                and ep["context_length"] >= m["context_length"]
                and ep["provider_name"] == m["provider_name"]
            )
            evidence.append(
                {
                    "slot": m["slot"],
                    "pass": passed,
                    "tag": m["provider_tag"],
                    "max_input_rate": ip,
                    "max_output_rate": op,
                    "context": ep["context_length"],
                    "provider": ep["provider_name"],
                }
            )
    return {"at": now(), "pass": all(r["pass"] for r in evidence), "routes": evidence}


def budget_gate(forecast, state, live):
    c = forecast["totals"]["conservative_usd"]
    cap_remaining = (state["cap"] - state["charged"] - state["held"]) / 1e6
    net = (
        min(micro_floor(live), state["start"] - state["charged"])
        - state["prior_hold"]
        - state["held"]
        - state["protected"]
    ) / 1e6
    return {
        "pass": c <= 350
        and c <= cap_remaining
        and c <= net
        and cap_remaining - c >= 30
        and forecast["totals"]["expected_usd"] <= c * 0.8,
        "conservative_usd": c,
        "expected_usd": forecast["totals"]["expected_usd"],
        "remaining_global_after_calibration_and_holds_usd": cap_remaining,
        "live_net_after_holds_and_protected_usd": net,
        "headroom_after_conservative_usd": cap_remaining - c,
        "minimum_completion_headroom_usd": 30,
        "protected_external_reserve_usd": state["protected"] / 1e6,
        "retry_contingency_included_once_in_forecast": True,
    }


def launch_gate():
    p = load(SHARED / "plan.json")
    metrics = calibration_metrics()
    forecast = estimate()
    b = Budget(BASE / "budget.sqlite3")
    state = b.summary()
    live = balance()
    routes = route_refresh(p)
    integrity = load(SHARED / "eligibility.json")
    test = load(SHARED / "offline_check.json")
    q = metrics["qwen"]
    full = metrics["full12"]
    reason = metrics["rationale"]
    calls = all_calls()
    anomaly = any(c.get("charged_micro_usd") is None for c in calls)
    final_coverage = {r["logical"] for r in calls if r["phase"] == "calibration"}
    final_complete = final_coverage == set(p["calibration_order"])
    cost = budget_gate(forecast, state, live["remaining_usd"])
    cost["arithmetic_pass"] = cost["pass"]
    cost["final_calibration_complete"] = final_complete
    cost["pass"] = (
        cost["pass"]
        and final_complete
        and all(c["fresh_n"] > 0 for c in forecast["calibration"].values())
    )
    waiver = qwen_exception(metrics, p["plan_hash"])
    gates = {
        "dataset_evidence": {
            "pass": integrity["packets"] == {"full": 1500, "A_cot": 1500, "B_cot": 1195}
            and integrity["cot_parity"]["counts"] == {"matched": 2695}
            and test["pass"],
            "evidence": "eligibility.json; all archive hashes and CoT parity verified; offline_check.json",
        },
        "five_routes_and_billing": {
            "pass": routes["pass"]
            and not p["context_bound_failures"]
            and not anomaly
            and len({m["model"].split("/")[1] for m in p["models"]}) == 5
            and state["held"] == 0,
            "routes": routes,
            "context_bound_failures": len(p["context_bound_failures"]),
            "new_billing_anomaly": anomaly,
            "prior_hold_retained_micro_usd": state["prior_hold"],
        },
        "qwen_calibration": {
            "pass": q["intended"] == 84
            and q["usable"] >= 80
            and q["valid_rate"] >= 0.9
            and final_complete
            and waiver["effective_defect_predicate_pass"]
            and all(n < 2 for n in metrics["qwen_truncations"].values()),
            "original_policy_pass": q["intended"] == 84
            and q["usable"] >= 80
            and q["valid_rate"] >= 0.9
            and final_complete
            and not metrics["systematic_required_field_defects"]
            and all(n < 2 for n in metrics["qwen_truncations"].values()),
            "scoped_v6_exception": waiver,
            "observed": q,
            "systematic_defects": metrics["systematic_required_field_defects"],
            "truncations": metrics["qwen_truncations"],
        },
        "revised_full_rubric": {
            "pass": full["intended"] == 60
            and full["usable"] >= 54
            and full["valid_rate"] >= 0.9
            and reason["eligible_including_unresolved_engagement"] >= 8
            and reason["resolution_rate"] >= 0.75,
            "observed": full,
            "rationale": reason,
            "known_authored_regression_test": "Five of five historical p-924 B rationale quotes recovered; fresh fields independently validated.",
        },
        "cost_completion": cost,
        "freeze": {
            "pass": (SHARED / "freeze.json").exists() and not (BASE / "STOP").exists(),
            "plan_hash": p["plan_hash"],
            "semantic_files": load(SHARED / "freeze.json")["semantic_files"],
        },
    }
    result = {
        "at": now(),
        "epoch": time.time(),
        "plan_hash": p["plan_hash"],
        "all_pass": all(g["pass"] for g in gates.values()),
        "gates": gates,
        "live_allowance": live,
        "forecast": forecast["totals"],
        "blocked_reasons": [name for name, g in gates.items() if not g["pass"]],
        "authority": "User conditional production authority; no further confirmation if all gates pass. No accuracy claim.",
    }
    save(BASE / "launch_gate.json", result)
    if not result["all_pass"]:
        from runner import stop

        stop("Launch gate failed: " + ", ".join(result["blocked_reasons"]))
    return result


if __name__ == "__main__":
    print(dumps(launch_gate()))
