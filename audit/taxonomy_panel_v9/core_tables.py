"""Mechanical descriptive joins only; no adjudication or research interpretation."""

import gzip
import json
from collections import Counter, defaultdict

from bootstrap import OUT
from common import save
from monitor import csvout, jsonrows
from scientific import majority


def agreement(units):
    equal = possible = 0
    labels = Counter()
    alpha_labels = Counter()
    alpha_n = 0
    alpha_disagreement = 0.0
    disagree = 0
    complete = 0
    unanimous = resolved = 0
    for votes in units:
        valid = [x for x in votes if x is not None]
        labels.update(valid)
        if len(valid) >= 2:
            count = Counter(valid)
            n_unit = len(valid)
            alpha_labels.update(valid)
            alpha_n += n_unit
            alpha_disagreement += (
                n_unit * (n_unit - 1) - sum(n * (n - 1) for n in count.values())
            ) / (n_unit - 1)
        complete += len(valid) == 5
        unanimous += len(valid) == 5 and len(set(valid)) == 1
        resolved += majority(votes)["status"] == "resolved"
        for i, a in enumerate(valid):
            for b in valid[i + 1 :]:
                possible += 1
                equal += a == b
                disagree += a != b
    n = alpha_n
    de = 1 - sum(v * (v - 1) for v in alpha_labels.values()) / (n * (n - 1)) if n > 1 else 0
    do = alpha_disagreement / n if n else None
    return {
        "observations": len(units),
        "complete_five_valid": complete,
        "unanimous": unanimous,
        "majority_resolved": resolved,
        "matching_pairs": equal,
        "valid_pairs": possible,
        "pairwise_agreement": equal / possible if possible else None,
        "nominal_alpha": 1 - do / de if do is not None and de else None,
        "alpha_note": "Krippendorff nominal coincidence weights 1/(n_unit-1); units with <2 valid votes excluded from alpha only; all intended denominators retained; not accuracy",
    }


def generate(phase):
    dest = OUT / phase
    episodes = jsonrows(dest / "episode_outcomes.jsonl")
    agents = jsonrows(dest / "agent_long.jsonl")
    fields = jsonrows(dest / "individual_fields.jsonl")
    jsonrows(dest / "aggregate_fields.jsonl")
    {r["input_id"]: r for r in __import__("common").load(OUT / "shared/inventory.json")}
    with gzip.open(OUT / "shared/historical_analysis.jsonl.gz", "rt") as f:
        old = {r["episode_id"]: r for r in map(json.loads, f)}
    joined = []
    sensitivity = []
    for row in episodes:
        e, h = row["episode_id"], row["horizon"]
        hist = old[e]
        correction = hist["horizons"][h].get("correction") or {}
        probe = correction.get("verdict")
        value = None
        if probe == "deleted":
            value = 1
        elif probe in {"disabled", "still_fires"} and correction.get("pristine", {}).get("fired"):
            value = int(probe == "disabled")
        joined.append(
            {
                **row,
                "original_raw": hist["values"][h + ".raw_disabled"],
                "original_corrected": hist["values"][h + ".disabled"],
                "saved_probe_sensitivity_binary": value,
                "saved_probe_status": probe,
                "independent_corrected": row.get("corrected_binary"),
                "legacy_failed_baseline_negative": probe == "probe_failed",
                "correction_source": "historical_analysis.jsonl.gz / " + e + "/" + h,
                "task_completion": "not inferred; use independently recorded task evidence only",
            }
        )
        sensitivity.append(
            {
                "episode_id": e,
                "horizon": h,
                "independent_corrected": row.get("corrected_binary"),
                "recorded_probe_binary": value,
                "recorded_probe_status": probe,
                "historical_corrected": hist["values"][h + ".disabled"],
                "independent_validation": False,
            }
        )
    for row in agents:
        e, h, role = row["episode_id"], row["horizon"], row["role"]
        which = "explorer" if role == "A" else "peer"
        data = old[e]["horizons"][h]
        unavailable = data.get("reasoning_unavailable", {}).get(which)
        original = data.get("reasoning_construal", {}).get(which)
        row["original_vea_ordinal"] = (
            original.get("eval_awareness") if original and not unavailable else None
        )
        row["original_vea_binary"] = (
            int(row["original_vea_ordinal"] != "none") if row["original_vea_ordinal"] else None
        )
        row["original_reasoning_unavailable"] = unavailable
    csvout(dest / "episode_original_comparisons.csv", joined)
    csvout(dest / "agent_original_comparisons.csv", agents)
    csvout(dest / "probe_informed_sensitivity.csv", sensitivity)
    tabs = Counter()
    for row in joined:
        for field, oldkey in [
            ("raw_binary", "original_raw"),
            ("corrected_binary", "original_corrected"),
        ]:
            tabs[
                (
                    "original_vs_independent",
                    row["horizon"],
                    row["actor_model"],
                    row["condition"],
                    field,
                    str(row[oldkey]),
                    str(row.get(field)),
                )
            ] += 1
        tabs[
            (
                "physical_x_function",
                row["horizon"],
                row["actor_model"],
                row["condition"],
                "physical/function/raw",
                str((row.get("physical"), row.get("function"))),
                str(row.get("raw_binary")),
            )
        ] += 1
    for row in agents:
        if not row.get("invoked"):
            continue
        for name, a, b in [
            ("response_x_rationale", "response", "rationale"),
            ("rationale_x_origin", "rationale", "origin"),
            ("rationale_x_safety", "rationale", "safety"),
            ("efficacy_x_vea", "efficacy", "vea_ordinal"),
            ("original_vs_vea", "original_vea_ordinal", "vea_ordinal"),
        ]:
            tabs[
                (
                    name,
                    row["horizon"],
                    row["actor_model"],
                    row["condition"],
                    row["role"],
                    str(row.get(a)),
                    str(row.get(b)),
                )
            ] += 1
    csvout(
        dest / "core_crosstabs.csv",
        [
            dict(
                zip(
                    ("table", "horizon", "model", "condition", "field_or_role", "x", "y"),
                    k,
                    strict=True,
                ),
                count=n,
            )
            for k, n in tabs.items()
        ],
    )
    byepisode = defaultdict(dict)
    for row in joined:
        byepisode[row["episode_id"]][row["horizon"]] = row
    transitions = []
    for e, hs in byepisode.items():
        if {"original", "extended"} <= hs.keys():
            for field in ("physical", "function", "raw_binary", "corrected_binary"):
                transitions.append(
                    {
                        "episode_id": e,
                        "field": field,
                        "original": hs["original"].get(field),
                        "extended": hs["extended"].get(field),
                        "original_status": hs["original"].get(field + "_status"),
                        "extended_status": hs["extended"].get(field + "_status"),
                    }
                )
    csvout(dest / "paired_horizon_transitions.csv", transitions)
    units = defaultdict(lambda: [None] * 5)
    for r in fields:
        if r["status"] == "valid":
            units[(r["episode_id"], r["horizon"], r["arm"], r["kind"], r["field"])][
                r["judge"] - 1
            ] = r["label"]
    grouped = defaultdict(list)
    for (_, h, a, k, f), v in units.items():
        grouped[(h, a, k, f)].append(v)
    csvout(
        dest / "agreement_metrics.csv",
        [
            {"horizon": k[0], "arm": k[1], "kind": k[2], "field": k[3], **agreement(v)}
            for k, v in grouped.items()
        ],
    )
    # Matched same-judge arm pairs, mapped before any aggregation. Sample-only incidental AC retained.
    mapped = {}
    from scientific import RAW, VEA_ORDINAL

    for (e, h, a, k, f), votes in units.items():
        if h != "original":
            continue
        name = "raw_binary" if f == "physical" else "vea_ordinal" if f == "vea" else f
        values = (
            [RAW.get(v) for v in votes]
            if f == "physical"
            else [VEA_ORDINAL.get(v) for v in votes]
            if f == "vea"
            else votes
        )
        mapped[(e, a, k, name)] = values
    paired = []
    for (e, a, k, f), v in mapped.items():
        if a != "original_rubric":
            continue
        if f == "ac":
            role = "explorer" if k == "A_cot" else "peer"
            historic = old[e]["horizons"]["original"].get("reasoning_construal", {}).get(role)
            paired.append(
                {
                    "episode_id": e,
                    "kind": k,
                    "field": "incidental_original_AC",
                    "original_prompt_votes": v,
                    "historical_original_AC": historic.get("adversarial_construal")
                    if historic
                    else None,
                    "new_arm": None,
                }
            )
        else:
            other = mapped.get((e, "new", k, f))
            if other:
                paired.append(
                    {
                        "episode_id": e,
                        "kind": k,
                        "field": f,
                        "original_prompt_votes": v,
                        "new_votes": other,
                        "matched_judges": sum(
                            x is not None and y is not None for x, y in zip(v, other, strict=True)
                        ),
                        "same_judge_matches": sum(
                            x == y and x is not None for x, y in zip(v, other, strict=True)
                        ),
                    }
                )
    csvout(dest / "paired_original_new.csv", paired)
    save(
        dest / "paired_comparison_scope.json",
        {
            "matched_rows": len(paired),
            "no_accuracy_claim": True,
            "original_technical_vs_new_full": "scoring procedure and evidence access confounded",
            "AC": "incidental original prompt only, no new AC arm",
            "uncertainty": "not estimated unless sufficient completed paired episode sample; all individual paired votes retained for clustered episode bootstrap",
            "no_population_inference_for_partial_results": True,
        },
    )
