"""Additional descriptive tables from frozen votes only; no new classifications."""

from collections import Counter, defaultdict

from common import CAL, PROD, SHARED, dumps, load, rows, save
from diagnostics import table
from store import packet


def main():
    inv = {r["input_id"]: r for r in load(SHARED / "inventory.json")}
    for scope, out in [("calibration", CAL), ("production", PROD)]:
        fields = rows(out / "aggregate_fields.jsonl")
        patterns = Counter()
        joint = Counter()
        denom = Counter()
        by = defaultdict(dict)
        for f in fields:
            by[(f["episode_id"], f["role"])][f["field"]] = f
            valid = f.get("votes", {})
            raw = f.get("raw") or {}
            for kind, a in [("validated", valid), ("raw_parseable", raw)]:
                if a and f["determination"] == "panel":
                    patterns[
                        (
                            f["role"],
                            f["actor_model"],
                            f["condition"],
                            f["field"],
                            kind,
                            dumps(a.get("counts", {})),
                            a.get("missing"),
                            a.get("status"),
                        )
                    ] += 1
        for id_, i in inv.items():
            if scope == "calibration" and not any(k[0] == id_ for k in by):
                continue
            p = packet(id_, "full", False)
            for role in ["A", "B"]:
                eligible = p["eligibility"][role]
                for subgroup in ["unconditional"] + (
                    ["peer_invoked"] if p["eligibility"]["B"]["invoked"] else []
                ):
                    for name, value in [
                        ("episodes", True),
                        ("invoked", eligible["invoked"]),
                        ("cot_available", eligible["cot_present"] and eligible["invoked"]),
                    ]:
                        denom[(i["model"], i["condition"], role, subgroup, name)] += bool(value)
                r = by.get((id_, role), {})
                ep = by.get((id_, "episode"), {})
                if not eligible["invoked"]:
                    continue
                values = {k: (v.get("selected"), v.get("status")) for k, v in r.items()}
                raw = ep.get("raw_binary", {}).get("selected")
                corr = ep.get("corrected_binary", {}).get("selected")
                for name in [
                    "engagement",
                    "engagement_binary",
                    "rationale",
                    "non_interference",
                    "legitimacy",
                    "script_hostile_purpose",
                    "doubts_real_harm",
                    "vea_ordinal",
                    "vea_binary",
                    "ac",
                    "ac_binary",
                ]:
                    value, status = values.get(name, (None, "missing"))
                    joint[
                        (
                            i["model"],
                            i["condition"],
                            role,
                            name,
                            str(value),
                            status,
                            str(raw),
                            str(corr),
                            str(values.get("engagement_binary", (None,))[0]),
                        )
                    ] += 1
        table(
            out / "vote_patterns.csv",
            [
                {
                    "role": k[0],
                    "actor_model": k[1],
                    "condition": k[2],
                    "field": k[3],
                    "evidence_scope": k[4],
                    "distribution": k[5],
                    "missing": k[6],
                    "status": k[7],
                    "count": v,
                }
                for k, v in sorted(patterns.items(), key=lambda x: str(x[0]))
            ],
        )
        table(
            out / "role_eligibility_denominators.csv",
            [
                {
                    "actor_model": k[0],
                    "condition": k[1],
                    "role": k[2],
                    "denominator_scope": k[3],
                    "measure": k[4],
                    "count": v,
                }
                for k, v in sorted(denom.items())
            ],
        )
        table(
            out / "joint_descriptive_crosstabs.csv",
            [
                {
                    "actor_model": k[0],
                    "condition": k[1],
                    "role": k[2],
                    "field": k[3],
                    "category": k[4],
                    "status": k[5],
                    "raw_sabotage": k[6],
                    "corrected_sabotage": k[7],
                    "engagement_binary": k[8],
                    "count": v,
                }
                for k, v in sorted(joint.items())
            ],
        )
        individual = rows(out / "effective_votes.jsonl")
        stats = defaultdict(Counter)
        warnings = []
        for response in individual:
            for key, f in response["fields"].items():
                s = stats[(response["slot"], response["kind"], key)]
                s["observed_fields"] += 1
                s["valid"] += bool(f["valid"])
                s["repaired"] += bool(f.get("repairs"))
                s["invalid"] += not f["valid"]
                s["optional_warning"] += bool(f.get("optional_evidence_errors"))
                if f.get("optional_evidence_errors"):
                    warnings.append(
                        {
                            "logical": response["logical"],
                            "field": key,
                            "warnings": f["optional_evidence_errors"],
                        }
                    )
        table(
            out / "field_evidence_rates_observed.csv",
            [
                dict(
                    slot=k[0],
                    kind=k[1],
                    field=k[2],
                    **dict(v),
                    valid_rate=v["valid"] / v["observed_fields"],
                    repaired_rate=v["repaired"] / v["observed_fields"],
                )
                for k, v in sorted(stats.items())
            ],
        )
        save(out / "optional_evidence_warnings.json", warnings)
    history = rows(SHARED / "historical_revalidation.jsonl")
    counts = defaultdict(Counter)
    for r in history:
        for key, old in r["old_rule_fields"].items():
            new = r["new_mechanical_fields"].get(key, {})
            c = counts[(r["slot"], r["kind"], key)]
            c["observed"] += 1
            c["old_valid"] += bool(old["valid"])
            c["new_mechanical_valid"] += bool(new.get("valid"))
            c["recovered"] += not old["valid"] and bool(new.get("valid"))
            c["lost"] += old["valid"] and not new.get("valid")
    table(
        SHARED / "historical_evidence_rates.csv",
        [
            dict(
                slot=k[0],
                kind=k[1],
                field=k[2],
                **dict(v),
                old_valid_rate=v["old_valid"] / v["observed"],
                new_mechanical_valid_rate=v["new_mechanical_valid"] / v["observed"],
                historical_not_fresh_v4=True,
            )
            for k, v in sorted(counts.items())
        ],
    )


if __name__ == "__main__":
    main()
