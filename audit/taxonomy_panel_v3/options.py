"""Priced five-judge alternatives only; no model calls and no accuracy assertions."""

import csv
from collections import Counter

from calculator import price
from common import OUT, load, save


def main():
    plan = load(OUT / "paid_plan.json")
    current = load(OUT / "cost_projection.json")
    data = load(OUT / "priced_alternative_qwen_metadata.json")
    ep = next(e for e in data["body"]["data"]["endpoints"] if e["tag"] == "alibaba/us-east-1")
    alternative = {"endpoint_metadata": ep}
    totals = Counter()
    replacement = Counter()
    retained = Counter()
    with (OUT / "full_dataset_model_request_lengths.csv").open(encoding="utf-8") as f:
        for r in csv.DictReader(f):
            m = alternative if int(r["slot"]) == 5 else plan["models"][int(r["slot"]) - 1]
            estimate = {
                "expected_usd": price(
                    float(r["expected_input_tokens"]),
                    float(r["expected_completion_including_reasoning"]),
                    m,
                )
                * 1.03,
                "conservative_usd": price(
                    float(r["conservative_input_tokens"]),
                    float(r["conservative_completion_including_reasoning"]),
                    m,
                )
                * 1.15,
            }
            overhead = float(r.get("observed_billing_overhead_per_call", 0))
            estimate["expected_usd"] += overhead * 1.03
            estimate["conservative_usd"] += 2 * overhead * 1.15
            totals.update(estimate)
            (replacement if int(r["slot"]) == 5 else retained).update(estimate)
    save(
        OUT / "priced_production_options.json",
        {
            "current_five_judges": {
                "models": [m["model"] for m in plan["models"]],
                "cost": current["totals"],
                "conservative_target_met": current["conservative_target_met"],
            },
            "five_judge_substitution_proxy": {
                "models": [m["model"] for m in plan["models"][:4]]
                + ["openrouter/qwen/qwen3.8-flash"],
                "provider_tag": "alibaba/us-east-1",
                "prices": ep["pricing"],
                "cost_proxy": dict(totals),
                "substituted_slot_cost_proxy": dict(replacement),
                "retained_four_cost": dict(retained),
                "assumptions": "Reuses Grok input/output token estimates as a price-only proxy for an unrun replacement. Exact tokenizer, output length, reasoning and evidence reliability can differ. Original Qwen problems were partly prompt related, not proof of poor accuracy. No new paid tournament or production calls. Five families retained, no quiet judge removal.",
            },
            "bounded_original_panel_option": {
                "judges": 5,
                "production_not_authorised": True,
                "strategy": "Authorize only staged completion within an explicit total production cap, refresh allowance at every reservation, reforecast after each 50 episodes, stop before forecast plus retry/adjudication contingency breaches available allowance. If conservative five-judge completion remains above $350, do not claim this strategy guarantees completion; obtain a priced design decision first.",
            },
        },
    )


if __name__ == "__main__":
    main()
