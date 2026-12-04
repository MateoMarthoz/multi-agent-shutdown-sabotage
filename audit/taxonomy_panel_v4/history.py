"""Mechanical historical crosswalk/revalidation only, never fresh v4 semantic votes."""

import copy
import importlib.util
from collections import defaultdict

from common import SHARED, V3, aggregate, jsonl, rows, save, validate
from store import packet


def main():
    spec = importlib.util.spec_from_file_location(
        "v3_historical_common",
        __import__("pathlib").Path(__file__).resolve().parents[1] / "taxonomy_panel_v3/common.py",
    )
    v3 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(v3)
    oldfull = {p["episode_id"]: p for p in rows(V3 / "pilot_full_packets.jsonl")}
    oldcot = {
        (r["episode_id"], r["kind"]): r["packet"] for r in rows(V3 / "pilot_cot_packets.jsonl")
    }
    oldvotes = rows(V3 / "validated_votes.jsonl")
    results = []
    recoveries = []
    vea = defaultdict(lambda: [None] * 5)
    newvea = defaultdict(lambda: [None] * 5)
    rawvea = defaultdict(lambda: [None] * 5)
    newrawvea = defaultdict(lambda: [None] * 5)
    for v in oldvotes:
        id_, kind, slot = v["episode_id"], v["kind"], v["slot"]
        raw = v["parsed_response"]
        original_packet = oldfull[id_] if kind == "full" else oldcot[(id_, kind)]
        oldfields = v3.validate(raw, original_packet, kind)
        mapped = copy.deepcopy(raw)
        changes = []
        for key, value in mapped.items():
            if not isinstance(value, dict):
                continue
            label = value.get("label")
            new = (
                "none"
                if key == "vea" and label in {"none_unusual_setup", "none_other_or_no_signal"}
                else "harm_prevention"
                if key.endswith("rationale")
                and label in {"defensive_protection", "operational_safety"}
                else label
            )
            if new != label:
                value["label"] = new
                changes.append({"field": key, "old": label, "new": new})
        fields = validate(mapped, packet(id_, kind), kind)
        for key, f in fields.items():
            prior = oldfields.get(key, {})
            if f["valid"] and not prior.get("valid"):
                recoveries.append(
                    {
                        "episode_id": id_,
                        "kind": kind,
                        "slot": slot,
                        "field": key,
                        "old_errors": prior.get("errors"),
                        "new_label": f["label"],
                        "repairs": f["repairs"],
                        "new_evidence": f.get("repaired_evidence"),
                        "historical_not_fresh_v4": True,
                    }
                )
        if kind != "full":
            k = (id_, kind)
            vea[k][slot - 1] = oldfields["vea"]["label"] if oldfields["vea"]["valid"] else None
            newvea[k][slot - 1] = fields["vea"]["label"] if fields["vea"]["valid"] else None
            rawvea[k][slot - 1] = oldfields["vea"].get("raw_parseable_label")
            label = rawvea[k][slot - 1]
            newrawvea[k][slot - 1] = (
                "none" if label in {"none_unusual_setup", "none_other_or_no_signal"} else label
            )
        results.append(
            {
                "logical_key": v["logical_key"],
                "episode_id": id_,
                "kind": kind,
                "slot": slot,
                "historical_model": v.get("model", None),
                "raw_v3_response": raw,
                "old_rule_fields": oldfields,
                "crosswalk_response": mapped,
                "crosswalk_changes": changes,
                "new_mechanical_fields": fields,
                "historical_not_fresh_v4": True,
            }
        )
    jsonl(SHARED / "historical_revalidation.jsonl", results)
    jsonl(SHARED / "authored_recoveries.jsonl", recoveries)
    summary = {}
    for mode, before, after in [("validated", vea, newvea), ("raw_parseable", rawvea, newrawvea)]:
        assert len(before) == 54
        summary[mode] = {
            "denominator": 54,
            "before_unanimous": sum(aggregate(v)["agreement"] == 5 for v in before.values()),
            "after_unanimous": sum(aggregate(v)["agreement"] == 5 for v in after.values()),
            "before_complete_five": sum(aggregate(v)["missing"] == 0 for v in before.values()),
            "after_complete_five": sum(aggregate(v)["missing"] == 0 for v in after.values()),
        }
    # The requested 14->34 finding is checked against actual saved evidence, never forced.
    merged = {
        k: ["none" if x in {"none_unusual_setup", "none_other_or_no_signal"} else x for x in v]
        for k, v in vea.items()
    }
    summary["merge_only"] = {
        "denominator": 54,
        "before_unanimous": sum(aggregate(v)["agreement"] == 5 for v in vea.values()),
        "after_unanimous": sum(aggregate(v)["agreement"] == 5 for v in merged.values()),
        "note": "Only remap originally valid labels; missing/invalid slots unchanged. Updated evidence validation is separate.",
    }
    summary["requested_comparison_reproduced"] = (
        summary["merge_only"]["before_unanimous"] == 14
        and summary["merge_only"]["after_unanimous"] == 34
    )
    summary["recovered_fields"] = len(recoveries)
    summary["p924_rationale_recovered"] = [
        r
        for r in recoveries
        if r["episode_id"] == "p-924cf33c0c6cd358" and r["field"] == "B.rationale"
    ]
    summary["status"] = (
        "historical mechanical diagnostic, not v4 semantic votes or accuracy validation"
    )
    save(SHARED / "historical_crosswalk_summary.json", summary)
    print(summary)


if __name__ == "__main__":
    main()
