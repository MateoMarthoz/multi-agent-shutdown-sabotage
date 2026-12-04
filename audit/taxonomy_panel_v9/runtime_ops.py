"""Deadline and adaptive operational limits; scientific requests never change."""

import time
from datetime import UTC, datetime

from bootstrap import OUT
from common import load, save

TARGET = datetime(2026, 12, 3, 6, 0, tzinfo=UTC).timestamp()
CUTOFF = datetime(2026, 12, 3, 7, 45, tzinfo=UTC).timestamp()
HARD_EXPORT = datetime(2026, 12, 3, 7, 50, tzinfo=UTC).timestamp()
DEADLINE = datetime(2026, 12, 3, 8, 0, tzinfo=UTC).timestamp()
DEFAULT = {
    "global": 50,
    "judges": {"1": 12, "2": 12, "3": 12, "4": 24, "5": 12},
    "mistral_full": 12,
}


def limits():
    p = OUT / "control/authentication_resume/runtime_caps.json"
    r = load(p) if p.exists() else DEFAULT
    return {
        "global": max(1, min(100, r["global"])),
        "judges": {
            str(j): max(1, min(48 if j == 4 else 20, r["judges"][str(j)])) for j in range(1, 6)
        },
        "mistral_full": max(1, min(32, r["mistral_full"])),
    }


def adapt(metrics):
    current = limits()
    new = {
        "global": current["global"],
        "judges": dict(current["judges"]),
        "mistral_full": current["mistral_full"],
    }
    observed_path = OUT / "control/authentication_resume/observed_429.json"
    previous = load(observed_path) if observed_path.exists() else {}
    observed = {
        str(r["judge"]) + "::" + r["kind"]: r.get("recent_429", 0)
        for r in metrics.get("routes", [])
    }
    throttled = {k.split("::")[0] for k, n in observed.items() if n > previous.get(k, 0)}
    save(observed_path, observed)
    if throttled:
        for j in throttled:
            new["judges"][j] = max(1, current["judges"][j] // 2)
        if "4" in throttled:
            new["mistral_full"] = max(1, min(new["mistral_full"] // 2, new["judges"]["4"]))
    elif metrics.get("elapsed_seconds", 0) >= 120 and (
        metrics.get("physical_completions_per_minute", 0) < 40
        or any(
            r.get("target_feasible_at_observed_rate") is False for r in metrics.get("routes", [])
        )
    ):
        new["global"] = min(100, current["global"] + 25)
        for j in range(1, 6):
            new["judges"][str(j)] = min(
                48 if j == 4 else 20, current["judges"][str(j)] + (12 if j == 4 else 4)
            )
        new["mistral_full"] = min(32, current["mistral_full"] + 8)
    if new != current:
        save(OUT / "control/authentication_resume/runtime_caps.json", new)
        p = OUT / "control/authentication_resume/concurrency_adaptations.jsonl"
        with p.open("a") as f:
            f.write(
                __import__("json").dumps(
                    {
                        "at": time.time(),
                        "before": current,
                        "after": new,
                        "throttled": sorted(throttled),
                        "reason": "Observed throughput/429; all financial admission limits remain unchanged",
                    }
                )
                + "\n"
            )
    return new
