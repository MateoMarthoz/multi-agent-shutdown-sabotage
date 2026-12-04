"""Separate schema compliance, field usability and individually rejected evidence."""

import sqlite3
from collections import Counter, defaultdict

from common import CAL, PROD, SHARED, jsonl, load, rows, save
from diagnostics import all_calls, effective_votes, required_validity, table
from plan import slot


def main():
    calls = all_calls()
    plan = load(SHARED / "plan.json")
    summary = {}
    for scope, out in [("calibration", CAL), ("production", PROD)]:
        votes = effective_votes(scope)
        items = []
        fields = []
        counts = defaultdict(Counter)
        for v in votes.values():
            for key, f in v["fields"].items():
                record = {
                    "logical": v["logical"],
                    "episode_id": v["episode_id"],
                    "slot": v["slot"],
                    "kind": v["kind"],
                    "field": key,
                    "valid": f["valid"],
                    "raw_schema_errors": v.get("response_schema_errors", []),
                    "fatal_errors": f["errors"],
                    "accepted_evidence": f.get("repaired_evidence", []),
                    "accepted_facts": f.get("accepted_facts", []),
                    "valid_despite_rejected_supplement": f.get(
                        "retained_despite_rejected_evidence", False
                    ),
                }
                fields.append(record)
                c = counts[(v["slot"], v["kind"], key)]
                c["observed_fields"] += 1
                c["usable_fields"] += bool(f["valid"])
                c["fields_with_rejected_supplements"] += bool(f.get("rejected_evidence"))
                c["usable_despite_rejected_supplements"] += bool(
                    f.get("retained_despite_rejected_evidence")
                )
                for i, item in enumerate(f.get("evidence_items", [])):
                    items.append({**record, "item_index": i, "item": item})
                    c["evidence_items"] += 1
                    c["accepted_items"] += bool(item["valid"])
                    c["rejected_items"] += not item["valid"]
        jsonl(out / "evidence_items.jsonl", items)
        jsonl(out / "field_evidence_decisions.jsonl", fields)
        for value in counts.values():
            for key in [
                "observed_fields",
                "usable_fields",
                "fields_with_rejected_supplements",
                "usable_despite_rejected_supplements",
                "evidence_items",
                "accepted_items",
                "rejected_items",
            ]:
                value.setdefault(key, 0)
        table(
            out / "evidence_item_field_rates.csv",
            [
                {
                    "slot": k[0],
                    "kind": k[1],
                    "field": k[2],
                    **dict(v),
                    "accepted_item_rate": v["accepted_items"] / v["evidence_items"]
                    if v["evidence_items"]
                    else None,
                    "field_usability_rate": v["usable_fields"] / v["observed_fields"],
                }
                for k, v in sorted(counts.items())
            ],
        )
        current = [c for c in calls if c["phase"] == scope]
        terminal = {c["logical"]: c for c in current}
        if scope == "calibration":
            req = [slot(k) for k in plan["calibration_order"]]
        else:
            with sqlite3.connect(SHARED / "slots.sqlite3") as c:
                c.row_factory = sqlite3.Row
                req = [dict(r) for r in c.execute("SELECT * FROM slots ORDER BY logical")]
        quality = required_validity(req, votes) if req else {}
        if req:
            jsonl(out / "required_field_records_unique.jsonl", quality["details"])
        summary[scope] = {
            "physical_attempts": len(current),
            "logical_attempted": len(terminal),
            "parseable_terminal": sum(c.get("parseable", False) for c in terminal.values()),
            "schema_compliant_terminal": sum(
                c.get("schema_compliant", False) for c in terminal.values()
            ),
            "required_field_complete_terminal": sum(
                c.get("required_field_complete", False) for c in terminal.values()
            ),
            "all_fields_valid_slots": sum(
                all(f["valid"] for f in v["fields"].values()) for v in votes.values()
            ),
            "usable_rate_is_not_schema_or_all_fields_valid": True,
            "required_validity": {k: v for k, v in quality.items() if k != "details"},
        }
    legacy = CAL / "qwen_cot_historical_comparator.jsonl"
    if legacy.exists():
        comparison = []
        for row in rows(legacy):
            v = dict(row)
            v["new_qwen_v5"] = v.pop("new_qwen_v4", None)
            v["final_v5_request_fingerprint"] = slot(v["episode_id"] + "__" + v["kind"] + "__5")[
                "fingerprint"
            ]
            v["legacy_column_name_corrected_in_this_view"] = True
            comparison.append(v)
        jsonl(CAL / "qwen_cot_final_v5_historical_comparator.jsonl", comparison)
    save(SHARED / "v5_compliance_metrics.json", summary)
    return summary


if __name__ == "__main__":
    main()
