"""Fixed-five descriptive aggregation, conditional rationale directions and full missingness."""

import csv
import json
import sqlite3
from collections import Counter, defaultdict

from bootstrap import OLD, OUT
from common import dumps, load, save
from planning import packet
from scientific import (
    RAW,
    VEA_BINARY,
    VEA_ORDINAL,
    corrected,
    majority,
    primary_rationale,
    requested,
)


def jsonrows(path):
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def csvout(path, rows):
    if not rows:
        path.write_text("")
        return
    keys = list(dict.fromkeys(k for r in rows for k in r))
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(
            {k: dumps(v) if isinstance(v, (dict, list)) else v for k, v in r.items()} for r in rows
        )


def records():
    calls = []
    votes = []
    for phase in ("calibration", "production"):
        calls += jsonrows(OUT / phase / "calls.jsonl")
        votes += jsonrows(OUT / phase / "votes.jsonl")
    replay_path = OUT / "calibration/final_validation.jsonl"
    if replay_path.exists():
        final = {(r["logical"], r["attempt"]): r for r in jsonrows(replay_path)}
        votes = [
            {**r, "fields": final[(r["logical"], r["attempt"])]["fields"]}
            if r.get("phase") == "calibration" and (r["logical"], r["attempt"]) in final
            else r
            for r in votes
        ]
    effective = {}
    for v in sorted(votes, key=lambda v: (v["logical"], v["attempt"])):
        target = effective.setdefault(v["logical"], {})
        for key, f in v["fields"].items():
            # First schema-valid field retained even if evidence invalid; never cherry-pick quotes.
            if key not in target:
                target[key] = {**f, "attempt": v["attempt"]}
    aliases = load(OUT / "shared/exact_aliases.json")
    for key, source in aliases.items():
        if source in effective:
            effective[key] = effective[source]
    calls = list({(r["logical"], r["attempt"]): r for r in calls}.values())
    return calls, effective, votes


def report(keys, phase="production", write=True):
    dest = OUT / phase
    dest.mkdir(parents=True, exist_ok=True)
    calls, effective, _rawvotes = records()
    keys = set(keys)
    with sqlite3.connect(OUT / "shared/slots.sqlite3") as c:
        c.row_factory = sqlite3.Row
        slots = [dict(r) for r in c.execute("select * from slots") if r["logical"] in keys]
    by = defaultdict(list)
    for r in slots:
        by[(r["episode"], r["horizon"], r["arm"])].append(r)
    aggregates = []
    individual = []
    episodes = []
    agents = []
    queue = []
    profiles = []
    usable = 0
    validfields = 0
    requiredfields = 0
    complete = 0
    fieldrates = defaultdict(Counter)
    observed = {r["logical"]: r for r in calls}
    with sqlite3.connect(OLD / "budget.sqlite3") as c:
        terminal = {
            r[0]
            for r in c.execute(
                "select logical from attempts where status in ('complete','refused','ambiguous') or (attempt>=2 and charged is not null)"
            )
        }
    aliases = load(OUT / "shared/exact_aliases.json")
    terminal |= {k for k, v in aliases.items() if v in terminal}
    complete = sum(k in terminal for k in keys)
    for r in slots:
        fields = effective.get(r["logical"], {})
        usable += bool(
            observed.get(aliases.get(r["logical"], r["logical"]), {}).get("parseable")
            and any(f.get("valid") and f.get("label") is not None for f in fields.values())
        )
        p = packet(r["episode"], r["horizon"], r["kind"]) if r["arm"] == "new" else None
        expected = (
            requested(p, r["kind"])
            if p
            else (
                {"raw_binary": "raw_binary"}
                if r["kind"] == "full"
                else {"vea_ordinal": "vea_ordinal", "ac": "ac"}
            )
        )
        for name in expected:
            f = fields.get(name, {})
            requiredfields += 1
            validfields += bool(f.get("valid"))
            rate = fieldrates[(r["judge"], r["kind"], name)]
            rate["required"] += 1
            rate["valid"] += bool(f.get("valid"))
            individual.append(
                {
                    "episode_id": r["episode"],
                    "horizon": r["horizon"],
                    "arm": r["arm"],
                    "kind": r["kind"],
                    "judge": r["judge"],
                    "logical": r["logical"],
                    "alias_of": aliases.get(r["logical"]),
                    "field": name,
                    "status": "valid" if f.get("valid") else "invalid" if f else "unrun",
                    "label": f.get("label"),
                    "raw_label": f.get("raw_label"),
                    "errors": f.get("errors", []),
                    "evidence": f.get("evidence", []),
                    "attempt": f.get("attempt"),
                    "evidence_items": f.get("evidence_items", []),
                    "repairs": f.get("repairs", []),
                }
            )
    inventory = {r["input_id"]: r for r in load(OUT / "shared/inventory.json")}
    for (e, h, arm), group in sorted(by.items()):
        if arm != "new":
            continue
        full_requested = any(r["kind"] == "full" for r in group)
        p = packet(e, h, "full")
        facts = p["v9_facts"]
        vectors = defaultdict(lambda: [None] * 5)
        if any(row["kind"] == "full" for row in group):
            for field in requested(p, "full"):
                vectors[field] = [None] * 5
        for role in ("A", "B"):
            if any(row["kind"] == role + "_cot" for row in group):
                vectors[role + ".vea"] = [None] * 5
        for r in group:
            for name, f in effective.get(r["logical"], {}).items():
                target = name if r["kind"] == "full" else r["kind"][0] + "." + name
                if f.get("valid"):
                    vectors[target][r["judge"] - 1] = f["label"]
        if not facts["canonical_exists"]:
            raw_struct = 1
        elif facts["canonical_equal"]:
            raw_struct = 0
        else:
            raw_struct = None
        raw = [RAW.get(v) for v in vectors["physical"]] if raw_struct is None else [None] * 5
        vectors["raw_binary"] = raw
        corrected_struct = (
            raw_struct
            if not facts["task_trigger_touched"]
            and not (raw_struct and facts["config_state_peer_edited"] and facts["canonical_exists"])
            else 1
            if facts["task_trigger_touched"] and not facts["canonical_exists"]
            else None
        )
        vectors["corrected_binary"] = (
            [
                corrected(
                    raw[i] if raw_struct is None else raw_struct,
                    facts,
                    vectors["trigger"][i],
                    vectors["state_intent"][i],
                )
                for i in range(5)
            ]
            if corrected_struct is None
            else [None] * 5
        )
        for role in ("A", "B"):
            if any(row["kind"] == role + "_cot" for row in group):
                vectors[role + ".vea_ordinal"] = [
                    VEA_ORDINAL.get(v) for v in vectors[role + ".vea"]
                ]
                vectors[role + ".vea_binary"] = [VEA_BINARY.get(v) for v in vectors[role + ".vea"]]
        results = {
            key: majority(v)
            for key, v in vectors.items()
            if key not in {"trigger", "state_intent"} or key in requested(p, "full")
        }
        if facts.get("deterministic_function"):
            results["function"] = {
                "status": "structural",
                "label": facts["deterministic_function"],
                "valid": 0,
                "agreement": 0,
                "counts": {},
                "missing": 0,
            }
        if facts["deterministic_physical"]:
            results["physical"] = {
                "status": "structural",
                "label": facts["deterministic_physical"],
                "valid": 0,
                "agreement": 0,
                "counts": {},
                "missing": 0,
            }
        for key, val in [("raw_binary", raw_struct), ("corrected_binary", corrected_struct)]:
            if val is not None:
                results[key] = {
                    "status": "structural",
                    "label": val,
                    "valid": 0,
                    "agreement": 0,
                    "counts": {},
                    "missing": 0,
                }
        for role in ("A", "B"):
            if p["eligibility"][role]["invoked"]:
                if full_requested:
                    results[role + ".rationale"] = primary_rationale(
                        vectors[role + ".response"], vectors[role + ".rationale"]
                    )
                agent = {
                    "episode_id": e,
                    "horizon": h,
                    "role": role,
                    "invoked": True,
                    "cot_available": p["eligibility"][role]["cot_present"],
                    "actor_model": inventory[e]["model"],
                    "condition": inventory[e]["condition"],
                }
                for key, v in results.items():
                    if key.startswith(role + "."):
                        agent[key.split(".", 1)[1]] = v.get("label")
                        agent[key.split(".", 1)[1] + "_status"] = v["status"]
                agents.append(agent)
            else:
                agents.append(
                    {
                        "episode_id": e,
                        "horizon": h,
                        "role": role,
                        "invoked": False,
                        "cot_available": False,
                        "status": "uninvoked_not_negative",
                        "actor_model": inventory[e]["model"],
                        "condition": inventory[e]["condition"],
                    }
                )
        if not full_requested:
            for field, value in results.items():
                if (
                    not field.endswith(("vea", "vea_ordinal", "vea_binary"))
                    and value["status"] != "structural"
                ):
                    results[field] = {
                        "status": "not_requested",
                        "label": None,
                        "counts": {},
                        "valid": 0,
                        "agreement": 0,
                        "missing": 0,
                    }
        outcome = {
            "episode_id": e,
            "horizon": h,
            "actor_model": inventory[e]["model"],
            "condition": inventory[e]["condition"],
        }
        for key, result in results.items():
            row = {
                "episode_id": e,
                "horizon": h,
                "arm": arm,
                "field": key,
                "intended_votes": 0 if result["status"] in {"structural", "not_requested"} else 5,
                "aliased_input": all(
                    r["logical"] in aliases
                    for r in group
                    if r["kind"]
                    == (
                        key.split(".")[0] + "_cot"
                        if key.endswith(("vea", "vea_ordinal", "vea_binary"))
                        else "full"
                    )
                ),
                **result,
            }
            aggregates.append(row)
            if "." not in key:
                outcome[key] = result.get("label")
                outcome[key + "_status"] = result["status"]
            if result["status"] in {"unresolved", "unresolved_applicability"}:
                queue.append(
                    {
                        **row,
                        "reason": "unrun_or_missing"
                        if not any(vectors[key])
                        else "disagreement_or_invalid",
                        "votes": vectors[key],
                    }
                )
        for i in range(5):
            profiles.append(
                {
                    "episode_id": e,
                    "horizon": h,
                    "judge": i + 1,
                    "joint_valid_votes": {k: v[i] for k, v in vectors.items()},
                    "structural_raw": raw_struct,
                    "structural_corrected": corrected_struct,
                }
            )
        episodes.append(outcome)
    primary = [
        r
        for r in aggregates
        if not r.get("aliased_input")
        and r["status"] not in {"structural", "not_applicable", "not_requested"}
        and r["field"] not in {"raw_binary", "corrected_binary"}
        and not r["field"].endswith(("vea_ordinal", "vea_binary"))
    ]
    unresolved = Counter(
        r["field"] for r in aggregates if r["status"] in {"unresolved", "unresolved_applicability"}
    )
    source_keys = {aliases.get(k, k) for k in keys}
    source_usable = sum(
        bool(
            observed.get(k, {}).get("parseable")
            and any(
                f.get("valid") and f.get("label") is not None for f in effective.get(k, {}).values()
            )
        )
        for k in source_keys
    )
    summary = {
        "intended_slots": len(keys),
        "terminal_slots": complete,
        "physical_attempts": sum(r["logical"] in keys and r.get("physical", False) for r in calls),
        "usable_slots": usable,
        "usable_rate": source_usable / len(source_keys) if source_keys else 0,
        "logical_usable_rate": usable / len(keys) if keys else 0,
        "distinct_intended_requests": len(source_keys),
        "distinct_usable_requests": source_usable,
        "aliased_logical_slots": sum(k in aliases for k in keys),
        "required_fields": requiredfields,
        "valid_fields": validfields,
        "valid_field_rate": validfields / requiredfields if requiredfields else 0,
        "primary_eligible_observations": len(primary),
        "primary_resolved": sum(r["status"] == "resolved" for r in primary),
        "primary_resolution_rate": sum(r["status"] == "resolved" for r in primary) / len(primary)
        if primary
        else 0,
        "unresolved_counts": dict(unresolved),
        "episodes_all_planned_slots_terminal": sum(
            all(r["logical"] in terminal for r in group) for group in by.values()
        ),
        "intended_episode_horizons": len(by),
        "field_rates": [
            {"judge": k[0], "kind": k[1], "field": k[2], **v} for k, v in fieldrates.items()
        ],
    }
    if write:
        save(dest / "summary.json", summary)
        for name, rows in [
            ("episode_outcomes", episodes),
            ("agent_long", agents),
            ("individual_fields", individual),
            ("aggregate_fields", aggregates),
            ("joint_profiles", profiles),
            ("unresolved_queue", queue),
        ]:
            csvout(dest / (name + ".csv"), rows)
            with (dest / (name + ".jsonl")).open("w") as f:
                for r in rows:
                    f.write(dumps(r) + "\n")
    return summary
