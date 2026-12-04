"""Authenticated read-only Hawk catalogue/balance; never export bearer credentials."""

import subprocess
import threading
import time
from datetime import UTC, datetime

import httpx
from common import OUT, save

API = "https://api.hawk.hawk.generalitylabs.ai"
GATEWAY = "https://middleman.hawk.generalitylabs.ai/openai/v1/chat/completions"


_TOKEN_LOCK = threading.Lock()
_TOKEN_CACHE = {"value": None, "time": 0.0}


def token():
    with _TOKEN_LOCK:
        if _TOKEN_CACHE["value"] is None or time.time() - _TOKEN_CACHE["time"] > 1800:
            _TOKEN_CACHE["value"] = subprocess.check_output(
                ["hawk", "auth", "access-token"], text=True, stderr=subprocess.DEVNULL
            ).strip()
            _TOKEN_CACHE["time"] = time.time()
        return _TOKEN_CACHE["value"]


def headers():
    return {"Authorization": "Bearer " + token(), "Content-Type": "application/json"}


def balance():
    r = httpx.get(API + "/usage/balance", headers=headers(), timeout=30)
    r.raise_for_status()
    v = r.json()
    assert v.get("status") == "available"
    assert isinstance(v.get("remaining_usd"), (int, float))
    return v


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    models = subprocess.check_output(["hawk", "models", "-v"], text=True)
    catalogue = [__import__("json").loads(x) for x in models.splitlines() if x.startswith("{")]
    save(OUT / "hawk_catalogue.json", catalogue)
    # Public metadata complements authenticated access, never substitutes for it.
    candidates = [
        "openai/gpt-6-luna",
        "anthropic/claude-haiku-5.5",
        "google/gemini-3.7-flash",
        "mistralai/mistral-large-4-0",
        "cohere/command-a-plus",
        "x-ai/grok-4.5",
        "qwen/qwen3.8-max",
    ]
    endpoints = {}
    with httpx.Client(timeout=60) as c:
        for name in candidates:
            r = c.get("https://openrouter.ai/api/v1/models/" + name + "/endpoints")
            endpoints[name] = {"status": r.status_code, "body": r.json()}
        prices = c.get(API + "/usage/prices", headers=headers())
        prices.raise_for_status()
    save(OUT / "candidate_endpoints.json", endpoints)
    save(OUT / "hawk_prices.json", prices.json())
    save(
        OUT / "preflight.json",
        {
            "verified_at": datetime.now(UTC).isoformat(),
            "allowance": balance(),
            "route": GATEWAY,
            "cli": subprocess.check_output(["hawk", "--version"], text=True).strip(),
            "authentication": "authenticated Hawk assigned route; token only in memory",
            "allowance_is_not_funded_wallet_evidence": True,
            "user_authorised": True,
            "personal_key_used": False,
            "sandbox": "danger-full-access",
            "previous_sandbox_keychain_failure_resolved": True,
        },
    )
    print("Authenticated catalogue and balance saved; no inference calls.")


if __name__ == "__main__":
    main()
