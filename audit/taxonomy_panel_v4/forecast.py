"""Model/type length forecasts with prior conservative guards and fresh Qwen usage."""

import csv
import math
import sqlite3
import statistics
from collections import Counter, defaultdict

from budget import Budget
from common import BASE, SHARED, V3, dumps, load, save
from diagnostics import all_calls


def price(tokens, output, model):
    p = model["endpoint_metadata"]["pricing"]
    ip = float(p["prompt"])
    op = float(p["completion"])
    for tier in p.get("overrides", []):
        if tokens >= tier.get("min_prompt_tokens", math.inf):
            ip = max(ip, float(tier.get("prompt", ip)))
            op = max(op, float(tier.get("completion", op)))
    return tokens * ip + output * op


def q95(xs):
    return sorted(xs)[min(len(xs) - 1, math.ceil(len(xs) * 0.95) - 1)] if xs else 0


def estimate():
    plan = load(SHARED / "plan.json")
    calls = all_calls()
    samples = defaultdict(list)
    failures = defaultdict(Counter)
    for c in calls:
        key = (c["slot"], c["kind"])
        u = c.get("usage", {})
        failures[key]["attempts"] += 1
        failures[key]["failure"] += c["status"] != "complete"
        failures[key]["refused"] += c["status"] == "refused"
        if isinstance(u.get("prompt_tokens"), int) and isinstance(u.get("completion_tokens"), int):
            m = plan["models"][c["slot"] - 1]
            excess = max(
                0, (u.get("cost") or 0) - price(u["prompt_tokens"], u["completion_tokens"], m)
            )
            samples[key].append(
                (c["message_bytes"], u["prompt_tokens"], u["completion_tokens"], excess)
            )
    old = load(V3 / "cost_projection.json")["calibration"]
    calibration = {}
    for m in plan["models"]:
        for kind in ("full", "A_cot", "B_cot"):
            key = (m["slot"], kind)
            s = samples[key]
            prior = old.get(str(key)) if m["slot"] < 5 else None
            if s:
                xs = [r[0] for r in s]
                ys = [r[1] for r in s]
                mx = statistics.mean(xs)
                my = statistics.mean(ys)
                slope = (
                    sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
                    / sum((x - mx) ** 2 for x in xs)
                    if len(set(xs)) > 1
                    else my / mx
                )
                intercept = my - slope * mx
                ratio = max(y / x for x, y in zip(xs, ys, strict=True))
                output = statistics.mean(r[2] for r in s)
                maxout = max(r[2] for r in s)
                p95 = q95([r[2] for r in s])
                overhead = statistics.mean(r[3] for r in s)
            elif prior:
                slope = prior["slope"]
                intercept = prior["intercept"]
                ratio = prior["max_ratio"]
                output = prior["output_mean"]
                maxout = prior["output_max"]
                p95 = prior["output_p95"]
                overhead = prior.get("observed_billing_excess_mean", 0)
            else:
                slope = 1 / 3
                intercept = 2048
                ratio = 0.5
                output = m["output_caps"][kind] / 2
                maxout = m["output_caps"][kind]
                p95 = maxout
                overhead = 0.001
            conservative_output = max(p95 * 1.25 + 256, maxout * 1.1)
            if prior:
                ratio = max(ratio, prior["max_ratio"])
                conservative_output = max(
                    conservative_output, prior["output_p95"] * 1.25 + 256, prior["output_max"] * 1.1
                )
                if len(s) < 8:
                    output = max(output, prior["output_mean"])
                overhead = max(overhead, prior.get("observed_billing_excess_mean", 0))
            elif len(s) < 20:
                conservative_output = max(conservative_output, m["output_caps"][kind] * 0.75)
            c = {
                "fresh_n": len(s),
                "slope": slope,
                "intercept": intercept,
                "max_ratio_guard": ratio,
                "expected_output": output,
                "conservative_output": min(m["output_caps"][kind], conservative_output),
                "billing_excess_mean": overhead,
                "prior_final_v3_guard_used": bool(prior),
                "observed_attempts": dict(failures[key]),
            }
            calibration[key] = c
    budget = Budget(BASE / "budget.sqlite3")
    state = budget.summary()
    with budget.connect() as db:
        terminal = {
            r[0]
            for r in db.execute(
                "SELECT DISTINCT logical FROM attempts WHERE status IN ('complete','refused')"
            )
        }
        exhausted = {
            r[0]
            for r in db.execute("SELECT logical FROM attempts GROUP BY logical HAVING COUNT(*)>=2")
        }
        used_attempts = Counter(
            {
                r[0]: r[1]
                for r in db.execute("SELECT logical,COUNT(*) FROM attempts GROUP BY logical")
            }
        )
    # Every final-v4 calibration slot eligible for exact reuse; all failed slots obey their remaining attempt count.
    sums = defaultdict(Counter)
    lengths = []
    remaining_count = 0
    with sqlite3.connect(SHARED / "slots.sqlite3") as db:
        db.row_factory = sqlite3.Row
        for rr in db.execute("SELECT * FROM slots ORDER BY episode,kind,slot"):
            r = dict(rr)
            m = plan["models"][r["slot"] - 1]
            key = (r["slot"], r["kind"])
            c = calibration[key]
            bytes_ = r["message_bytes"]
            ei = max(1, c["intercept"] + c["slope"] * bytes_)
            ci = max(ei * 1.25, bytes_ * c["max_ratio_guard"] * 1.15 + 1024)
            eo = c["expected_output"]
            co = c["conservative_output"]
            overhead = c["billing_excess_mean"]
            expected = (price(ei, eo, m) + overhead) * 1.03
            conservative = (price(ci, co, m) + 2 * overhead) * 1.15
            remaining = r["logical"] not in terminal and r["logical"] not in exhausted
            attempts_left = 2 - used_attempts[r["logical"]]
            maximum = r["reserved"] / 1e6 * max(0, attempts_left)
            if remaining:
                remaining_count += 1
                sums[key].update(
                    {
                        "requests": 1,
                        "expected_usd": expected,
                        "conservative_usd": conservative,
                        "stress_usd": maximum,
                    }
                )
            lengths.append(
                {
                    **r,
                    "remaining": remaining,
                    "expected_input": ei,
                    "conservative_input": ci,
                    "expected_output": eo,
                    "conservative_output": co,
                    "billing_overhead": overhead,
                    "expected_usd": expected,
                    "conservative_usd": conservative,
                    "stress_usd": maximum,
                    "token_estimator": "model-specific usage regression + historical ratio/max-output guard; strict byte fallback reservation separately",
                }
            )
    totals = {
        k: sum(v[k] for v in sums.values())
        for k in ("expected_usd", "conservative_usd", "stress_usd")
    }
    out = {
        "plan_hash": plan["plan_hash"],
        "remaining_logical_slots": remaining_count,
        "totals": totals,
        "calibration": {str(k): v for k, v in calibration.items()},
        "by_model_type": [{"slot": k[0], "kind": k[1], **dict(v)} for k, v in sorted(sums.items())],
        "global_budget": state,
        "assumptions": [
            "No unverified cache discounts; exact serialized message/schema lengths for all slots. Native tokenizer not exposed by Hawk; strict all-UTF8/NFKC byte fallback plus framing bound kept separately and validated against every observed input/output usage.",
            "Fresh final-v4 regression per model/type. Retained final-v3 max-ratio and p95/max-output guard never lowered solely because a small v4 sample is cheaper. Sparse CoT expected output uses at least prior mean; Qwen has only actual v4 samples, no Grok token proxy.",
            "Conservative input max(1.25*regression,1.15*maximum observed/prior tokens-per-byte +1024). Output max(1.25*p95+256,1.10*maximum), capped at frozen total output maximum. Sparse Qwen (<20 samples/type) uses at least 75% output cap.",
            "Expected adds 3% transport/failure overhead; conservative adds 15% on top of guarded token costs. Positive billing excess (including refusal fees) added at actual mean, doubled conservatively. This 15% is the planned failure/retry contingency; the separate $30 completion headroom is not counted again as spend.",
            "Strict stress assumes every remaining allowed attempt at its per-request reserved maximum. It may exceed global cap/allowance. Statistical conservative completion forecast is not a guarantee; transactional caps/protected reserve and per-batch rolling gates prevent overspend.",
            "Final calibration responses reuse exact packet/schema/provider/settings/fingerprint only. No v2/v3 semantic vote is reused. Existing historical outstanding hold stays outside v4 ledger and reduces available funds. No adjudication spending.",
        ],
    }
    save(SHARED / "forecast.json", out)
    with (SHARED / "full_dataset_length_estimates.csv").open(
        "w", newline="", encoding="utf-8"
    ) as f:
        w = csv.DictWriter(f, fieldnames=list(lengths[0]))
        w.writeheader()
        w.writerows(lengths)
    return out


if __name__ == "__main__":
    print(dumps(estimate()["totals"]))
