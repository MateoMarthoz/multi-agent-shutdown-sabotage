"""Length-aware v9 forecasts using final settings, native usage and retained conservative guards."""

import csv
import sqlite3
import statistics
from collections import defaultdict

from bootstrap import OLD, OUT
from common import load, save
from forecast import price, q95


def calls():
    records = []
    for phase in ("calibration", "production"):
        path = OUT / phase / "calls.jsonl"
        if path.exists():
            import json

            records.extend(json.loads(x) for x in path.read_text().splitlines())
    return list({(r["logical"], r["attempt"]): r for r in records}.values())


def forecast(keys=None, write=True):
    models = load(OUT / "shared/models.json")
    prior = load(OLD / "shared/forecast.json")["calibration"]
    samples = defaultdict(list)
    for r in calls():
        if r.get("reused_from"):
            continue
        u = r.get("usage", {})
        if isinstance(u.get("prompt_tokens"), int) and isinstance(u.get("completion_tokens"), int):
            samples[(r["slot"], r["kind"])].append(
                (
                    r["message_bytes"],
                    u["prompt_tokens"],
                    u["completion_tokens"],
                    max(
                        0,
                        (u.get("cost") or 0)
                        - price(u["prompt_tokens"], u["completion_tokens"], models[r["slot"] - 1]),
                    ),
                )
            )
    calibration = {}
    for m in models:
        for kind in ("full", "A_cot", "B_cot"):
            key = (m["slot"], kind)
            old = prior[str(key)]
            s = samples[key]
            d = dict(old)
            d["v9_n"] = len(s)
            if s:
                mx = statistics.mean(r[0] for r in s)
                my = statistics.mean(r[1] for r in s)
                den = sum((r[0] - mx) ** 2 for r in s)
                slope = sum((r[0] - mx) * (r[1] - my) for r in s) / den if den else my / mx
                d.update(
                    slope=max(0, slope),
                    intercept=my - max(0, slope) * mx,
                    max_ratio_guard=max(old["max_ratio_guard"], *(r[1] / r[0] for r in s)),
                    expected_output=statistics.mean(r[2] for r in s),
                    conservative_output=min(
                        m["output_caps"][kind],
                        max(
                            old["conservative_output"],
                            q95([r[2] for r in s]) * 1.25 + 256,
                            max(r[2] for r in s) * 1.1,
                        ),
                    ),
                    billing_excess_mean=max(
                        old["billing_excess_mean"], statistics.mean(r[3] for r in s)
                    ),
                )
            calibration[key] = d
    with sqlite3.connect(OLD / "budget.sqlite3") as c:
        terminal = {
            r[0]
            for r in c.execute(
                "select logical from attempts where logical like 'v9::%' and (status in ('complete','refused','ambiguous') or (attempt>=2 and charged is not null))"
            )
        }
    aliases = (
        load(OUT / "shared/exact_aliases.json")
        if (OUT / "shared/exact_aliases.json").exists()
        else {}
    )
    terminal |= {k for k, v in aliases.items() if v in terminal}
    sums = defaultdict(lambda: defaultdict(float))
    lengths = []
    with sqlite3.connect(OUT / "shared/slots.sqlite3") as c:
        c.row_factory = sqlite3.Row
        for rr in c.execute("SELECT * FROM slots ORDER BY logical"):
            r = dict(rr)
            if keys is None:
                if r["priority"] != "P0":
                    continue
            elif r["logical"] not in keys:
                continue
            m = models[r["judge"] - 1]
            d = calibration[(r["judge"], r["kind"])]
            n = r["message_bytes"]
            ei = max(1, d["slope"] * n + d["intercept"])
            ci = max(ei * 1.25, n * d["max_ratio_guard"] * 1.15 + 1024)
            eo = d["expected_output"]
            co = d["conservative_output"]
            excess = d["billing_excess_mean"]
            expected = (price(ei, eo, m) + excess) * 1.03
            cons = (price(ci, co, m) + 2 * excess) * 1.15
            alias_source = aliases.get(r["logical"])
            if alias_source:
                expected = 0
                cons = 0
            row = {
                **r,
                "expected_input_tokens": ei,
                "conservative_input_tokens": ci,
                "expected_output_tokens": eo,
                "conservative_output_tokens": co,
                "expected_usd": expected,
                "conservative_usd": cons,
                "theoretical_maximum_usd": 0 if alias_source else r["reserved"] / 1e6 * 2,
                "alias_of": alias_source,
                "physical_request_required": not bool(alias_source),
                "remaining": r["logical"] not in terminal,
            }
            lengths.append(row)
            if row["remaining"]:
                total = sums[(r["priority"], r["horizon"], r["judge"], r["kind"])]
                for k in ("expected_usd", "conservative_usd", "theoretical_maximum_usd"):
                    total[k] += row[k]
                total["remaining_slots"] += 1
                total["physical_requests_remaining"] += int(not bool(alias_source))
    result = {
        "version": "v9",
        "totals": {
            k: sum(v[k] for v in sums.values())
            for k in (
                "expected_usd",
                "conservative_usd",
                "theoretical_maximum_usd",
                "remaining_slots",
                "physical_requests_remaining",
            )
        },
        "by_priority_horizon_judge_type": [
            {"priority": k[0], "horizon": k[1], "judge": k[2], "kind": k[3], **v}
            for k, v in sums.items()
        ],
        "calibration": {str(k): v for k, v in calibration.items()},
        "assumptions": [
            "New v9 calls measured separately; v5/v6 retained token/length ratio and output-tail guards are conservative priors, not new v9 votes.",
            "No cache discounts; actual input price tiers, output including native billed reasoning, positive excess at twice observed mean conservatively.",
            "Input conservative max(1.25 regression,1.15 max observed/historical ratio times exact serialized content bytes +1024); output at least prior conservative tail, 1.25 current p95+256 or 1.10 current maximum, capped at unchanged output cap.",
            "Expected adds3%; conservative adds15% retry/failure contingency; additional$30 headroom not spend. Strict per-call byte/NFKC framing reservation is independent, theoretical maximum can exceed cap; no completion guarantee.",
            "No old v5/v6 scientific responses reused as v9. Missing/held slots preserved administratively, no resend.",
        ],
    }
    if write:
        save(OUT / "shared/forecast.json", result)
        with (OUT / "shared/full_dataset_length_estimates.csv").open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(lengths[0]))
            w.writeheader()
            w.writerows(lengths)
    return result


if __name__ == "__main__":
    print(forecast()["totals"])
