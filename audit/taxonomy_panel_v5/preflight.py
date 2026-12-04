"""Current authenticated Hawk route/account/allowance, no credential export."""

import hashlib
import json
import subprocess
import threading
import time
from datetime import UTC, datetime

import httpx
from common import SHARED, V3, dumps, load, save

API = "https://api.hawk.hawk.generalitylabs.ai"
GATEWAY = "https://middleman.hawk.generalitylabs.ai/openai/v1/chat/completions"
_TOKEN_LOCK = threading.Lock()
_TOKEN_CACHE = {"value": None, "time": 0.0}


def now():
    return datetime.now(UTC).isoformat()


def headers():
    with _TOKEN_LOCK:
        if _TOKEN_CACHE["value"] is None or time.time() - _TOKEN_CACHE["time"] > 1800:
            _TOKEN_CACHE["value"] = subprocess.check_output(
                ["hawk", "auth", "access-token"], text=True, stderr=subprocess.DEVNULL
            ).strip()
            auth = {"Authorization": "Bearer " + _TOKEN_CACHE["value"]}
            verified = httpx.get(API + "/auth/me", headers=auth, timeout=30)
            verified.raise_for_status()
            principal = hashlib.sha256(verified.json()["sub"].encode()).hexdigest()
            expected = load(V3 / "account_route_verification.json")[
                "stable_current_principal_sha256"
            ]
            if principal != expected:
                _TOKEN_CACHE["value"] = None
                raise ValueError("Hawk account identity changed; no dispatch authorised")
            _TOKEN_CACHE["time"] = time.time()
        return {
            "Authorization": "Bearer " + _TOKEN_CACHE["value"],
            "Content-Type": "application/json",
        }


def balance():
    r = httpx.get(API + "/usage/balance", headers=headers(), timeout=30)
    r.raise_for_status()
    data = r.json()
    if data.get("status") != "available" or not isinstance(data.get("remaining_usd"), (float, int)):
        raise ValueError("Authenticated allowance unavailable")
    return data


def main():
    assert not (SHARED / "preflight.json").exists(), "Start balance and cap must never reset"
    raw = subprocess.check_output(["hawk", "models", "-v"], text=True)
    catalogue = [json.loads(x) for x in raw.splitlines() if x.startswith("{")]
    old = load(V3 / "paid_plan.json")
    models = old["models"][:4]
    choices = [(m["model"].removeprefix("openrouter/"), m["provider_tag"]) for m in models] + [
        ("qwen/qwen3.8-flash", "alibaba/us-east-1")
    ]
    found = {
        m["name"].removeprefix("openrouter/"): m
        for m in catalogue
        if m.get("provider") == "openrouter" and not m.get("dead")
    }
    snapshots = []
    newmodels = []
    with httpx.Client(timeout=60) as c:
        metadata = c.get("https://openrouter.ai/api/v1/models")
        metadata.raise_for_status()
        lookup = {r["id"]: r for r in metadata.json()["data"]}
        me = c.get(API + "/auth/me", headers=headers())
        me.raise_for_status()
        identity = me.json()
        for slot, (name, tag) in enumerate(choices, 1):
            assert name in found, name
            r = c.get("https://openrouter.ai/api/v1/models/" + name + "/endpoints")
            r.raise_for_status()
            data = r.json()
            ep = next(e for e in data["data"]["endpoints"] if e["tag"] == tag)
            assert {"max_tokens", "response_format", "reasoning"} <= set(ep["supported_parameters"])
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
            m = (
                dict(models[slot - 1])
                if slot <= 4
                else {
                    "slot": 5,
                    "model": "openrouter/" + name,
                    "sampling": "provider default; temperature omitted",
                    "wire_format": "json_schema",
                    "reasoning_settings": {"max_tokens": 2048, "exclude": True},
                    "output_caps": {"full": 16384, "A_cot": 8192, "B_cot": 8192},
                }
            )
            if slot <= 4:
                # Exact successful final-v3 request parameters, with refreshed enforceable prices.
                m.setdefault("reasoning_settings", {"max_tokens": 1024, "exclude": True})
                m.setdefault("output_caps", {"full": 12288, "A_cot": 4096, "B_cot": 4096})
            m.update(
                provider_tag=tag,
                provider_name=ep["provider_name"],
                context_length=ep["context_length"],
                max_prompt_tokens=ep.get("max_prompt_tokens") or ep["context_length"],
                max_completion_tokens=ep.get("max_completion_tokens"),
                max_input_usd_per_million=ip,
                max_output_usd_per_million=op,
                endpoint_metadata=ep,
                model_metadata=lookup.get(name),
            )
            newmodels.append(m)
            snapshots.append(
                {"model": name, "authenticated_catalogue": found[name], "endpoints": data}
            )
    principal = hashlib.sha256(identity["sub"].encode()).hexdigest()
    assert (
        principal == load(V3 / "account_route_verification.json")["stable_current_principal_sha256"]
    ), "Different Hawk identity"
    held = load(V3 / "billing_reconciliation.json")["ledger_active_reservations_usd"]
    assert held >= 0.173655
    value = {
        "at": now(),
        "allowance": balance(),
        "prior_outstanding_hold_usd": held,
        "protected_reserve_usd": 75,
        "identity_sha256": principal,
        "same_v3_identity": True,
        "gateway": GATEWAY,
        "personal_keys": False,
        "funded_wallet_independently_verified": False,
        "models": newmodels,
        "prior_v3_receipted_spend": load(V3 / "billing_reconciliation.json")[
            "known_provider_receipt_charge_usd"
        ],
        "prior_v3_allowance": load(V3 / "balance_after.json"),
        "routing_evidence": snapshots,
        "scope": "v4 calibration then gated production only",
    }
    save(SHARED / "preflight.json", value)
    print(
        dumps(
            {
                "allowance": value["allowance"],
                "prior_hold": held,
                "models": [m["model"] for m in newmodels],
            }
        )
    )


if __name__ == "__main__":
    main()
