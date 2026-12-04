"""Recalculate exported forecast from exact per-model serialized-length estimates."""

import csv
import math
from collections import Counter, defaultdict

from common import OUT, dumps, load, save


def price(tokens, output, model):
    pricing = model["endpoint_metadata"]["pricing"]
    ip = float(pricing["prompt"])
    op = float(pricing["completion"])
    for tier in pricing.get("overrides", []):
        if tokens >= tier.get("min_prompt_tokens", math.inf):
            ip = max(ip, float(tier.get("prompt", ip)))
            op = max(op, float(tier.get("completion", op)))
    return tokens * ip + output * op


def main():
    plan = load(OUT / "paid_plan.json")
    totals = Counter()
    by = defaultdict(Counter)
    with (OUT / "full_dataset_model_request_lengths.csv").open(encoding="utf-8") as f:
        for r in csv.DictReader(f):
            m = plan["models"][int(r["slot"]) - 1]
            values = {
                "expected_usd": (
                    price(
                        float(r["expected_input_tokens"]),
                        float(r["expected_completion_including_reasoning"]),
                        m,
                    )
                    + float(r.get("observed_billing_overhead_per_call", 0))
                )
                * 1.03,
                "conservative_usd": (
                    price(
                        float(r["conservative_input_tokens"]),
                        float(r["conservative_completion_including_reasoning"]),
                        m,
                    )
                    + 2 * float(r.get("observed_billing_overhead_per_call", 0))
                )
                * 1.15,
                "stress_usd": float(r["reservation_usd"]) * 2,
            }
            totals.update(values)
            by[(r["slot"], r["kind"])].update(values)
    saved = load(OUT / "cost_projection.json")["totals"]
    delta = {k: totals[k] - saved[k] for k in totals}
    assert all(abs(v) < 1e-6 for v in delta.values()), delta
    result = {
        "totals": dict(totals),
        "difference_from_saved": delta,
        "per_model_type": {str(k): dict(v) for k, v in by.items()},
        "no_calls": True,
    }
    save(OUT / "cost_projection_reproduced.json", result)
    print(dumps(result["totals"]))


if __name__ == "__main__":
    main()
