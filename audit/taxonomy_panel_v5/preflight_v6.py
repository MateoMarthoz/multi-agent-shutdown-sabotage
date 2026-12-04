"""Read-only live v6 operational refresh; preserves frozen request settings and cap."""

import hashlib
import json
import sqlite3
import subprocess

import httpx
from budget import Budget, micro_floor
from common import BASE, SHARED, load, save
from control_v6 import CONTROL
from gates import route_refresh
from preflight import API, balance, headers, now


def refresh():
    p = load(SHARED / "plan.json")
    routes = route_refresh(p)
    raw = subprocess.check_output(["hawk", "models", "-v"], text=True)
    catalogue = [json.loads(s) for s in raw.splitlines() if s.startswith("{")]
    available = {
        m["name"] for m in catalogue if m.get("provider") == "openrouter" and not m.get("dead")
    }
    with sqlite3.connect(SHARED / "slots.sqlite3") as c:
        bounds = {
            r[0]: r[1] for r in c.execute("SELECT slot,MAX(input_bound) FROM slots GROUP BY slot")
        }
    checks = []
    with httpx.Client(timeout=45) as c:
        identity = c.get(API + "/auth/me", headers=headers())
        identity.raise_for_status()
        principal = hashlib.sha256(identity.json()["sub"].encode()).hexdigest()
        for m in p["models"]:
            r = c.get(
                "https://openrouter.ai/api/v1/models/"
                + m["model"].removeprefix("openrouter/")
                + "/endpoints"
            )
            r.raise_for_status()
            ep = next(x for x in r.json()["data"]["endpoints"] if x["tag"] == m["provider_tag"])
            max_prompt = ep.get("max_prompt_tokens") or ep["context_length"]
            max_output = ep.get("max_completion_tokens")
            output = max(m["output_caps"].values())
            ok = (
                m["model"] in available
                and {"reasoning", "response_format", "max_tokens"}
                <= set(ep["supported_parameters"])
                and bounds[m["slot"]] <= max_prompt
                and bounds[m["slot"]] + output <= ep["context_length"]
                and (max_output is None or output <= max_output)
                and ep["provider_name"] == m["provider_name"]
            )
            checks.append(
                {
                    "slot": m["slot"],
                    "model": m["model"],
                    "provider_tag": m["provider_tag"],
                    "pass": ok,
                    "max_input_bound": bounds[m["slot"]],
                    "max_prompt": max_prompt,
                    "max_completion": max_output,
                    "frozen_output_cap": output,
                    "context": ep["context_length"],
                    "supported_parameters": ep["supported_parameters"],
                }
            )
    live = balance()
    state = Budget(BASE / "budget.sqlite3").summary()
    external = (
        state["start"] - micro_floor(live["remaining_usd"]) - state["charged"] - state["held"]
    )
    result = {
        "at": now(),
        "plan_hash": p["plan_hash"],
        "pass": routes["pass"]
        and all(r["pass"] for r in checks)
        and principal == load(SHARED / "preflight.json")["identity_sha256"]
        and external <= 10000
        and state["held"] == 0,
        "routes": routes,
        "bounds_catalogue": checks,
        "same_account": principal == load(SHARED / "preflight.json")["identity_sha256"],
        "principal_sha256": principal,
        "live_allowance": live,
        "budget": state,
        "unexpected_debit_micro_over_charges_and_holds": external,
        "debit_tolerance_micro": 10000,
        "prior_hold_preserved": state["prior_hold"] == 173655,
        "no_personal_keys_or_route_fallback": True,
        "funded_wallet_independently_verified": False,
    }
    result["pass"] = (
        result["pass"]
        and result["prior_hold_preserved"]
        and state["cap"] <= 400000000
        and state["protected"] == 75000000
    )
    save(CONTROL / "fresh_preflight.json", result)
    if not result["pass"]:
        raise ValueError(
            "Fresh catalogue/account/billing/bounds check failed; see control_v6/fresh_preflight.json"
        )
    return result


if __name__ == "__main__":
    print(json.dumps(refresh()))
