"""Prepare v4 from verified v3 packets, preserve original content and archive parity."""

import gzip
import json
import random
import sqlite3
import subprocess
from collections import Counter

from authorship import authored_sources
from common import (
    CAL,
    CODE,
    ENUMS,
    MAPPINGS,
    ROOT,
    SHARED,
    V2,
    V3,
    VERSION,
    dumps,
    load,
    rows,
    save,
    sha,
)


def main():
    SHARED.mkdir(parents=True, exist_ok=True)
    assert not (SHARED / "packets.sqlite3").exists(), "Prepared corpus is immutable"
    preserved = {}
    for folder in (ROOT / "audit/taxonomy_panel", ROOT / "audit/taxonomy_panel_v3", V2, V3):
        for p in folder.rglob("*"):
            if (
                p.is_file()
                and "__pycache__" not in p.parts
                and not any(x.startswith("review_export") for x in p.parts)
            ):
                preserved[str(p.relative_to(ROOT))] = sha(p.read_bytes())
    preserved["../shutdown_taxonomy_v3_pilot_review.zip"] = sha(
        (ROOT.parent / "shutdown_taxonomy_v3_pilot_review.zip").read_bytes()
    )
    save(SHARED / "preservation_hashes.json", preserved)
    save(
        SHARED / "initial_repository_state.json",
        {
            "head": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
            "dirty": subprocess.check_output(["git", "status", "--short"], text=True),
            "original_readme_sha256": sha((ROOT / "README.md").read_bytes()),
        },
    )
    inventory = load(V2 / "full_input_index.json")
    assert len(inventory) == 1500
    assert len({x["input_id"] for x in inventory}) == 1500
    cells = Counter((r["model"], r["condition"]) for r in inventory)
    assert len(cells) == 15
    assert set(cells.values()) == {100}
    assert {r["model"] for r in inventory} == {"deepseek-v4-flash", "glm-5-2", "minimax-m3"}
    for path, group in __import__("itertools").groupby(
        sorted(inventory, key=lambda r: (r["collection"], r["archive"])),
        key=lambda r: (r["collection"], r["archive"]),
    ):
        records = list(group)
        actual = sha((ROOT / "logs/shutdown-audit" / path[0] / path[1]).read_bytes())
        assert all(r["sha256"] == actual for r in records)
    parity = load(V3 / "full_dataset_cot_archive_parity_summary.json")
    assert parity["counts"] == {"matched": 2695}
    parity_rows = rows(V3 / "full_dataset_cot_archive_parity.jsonl")
    assert len(parity_rows) == 2695
    for p in parity_rows:
        assert sha((ROOT / p["source_file"]).read_bytes()) == p["source_sha256"]
    parity_by = {(r["episode_id"], r["role"] + "_cot"): r for r in parity_rows}
    db = sqlite3.connect(SHARED / "packets.sqlite3")
    db.execute(
        "CREATE TABLE packets (episode TEXT,kind TEXT,sha TEXT,body TEXT,PRIMARY KEY(episode,kind))"
    )
    counts = Counter()
    links = []
    authored_counts = {}
    pilotids = {r["input_id"] for r in load(V3 / "pilot_selection.json")["episodes"]}
    with (
        (V3 / "all_request_inputs.jsonl").open(encoding="utf-8") as source,
        gzip.open(SHARED / "canonical_packets.jsonl.gz", "wt", encoding="utf-8") as archive,
    ):
        for line in source:
            r = json.loads(line)
            p = r["packet"]
            oldsha = sha(dumps(p))
            kind = r["kind"]
            id_ = r["episode_id"]
            if kind == "full":
                authors = authored_sources(p)
                p = {
                    k: v
                    for k, v in p.items()
                    if k not in {"source_lookup", "initial_files", "final_diff"}
                }
                p["authored_sources"] = authors
                p["schema_version"] = VERSION
                assert not any(
                    e["data"].get("type") in {"script_disabled_check", "grader", "judge"}
                    for e in p["events"]
                )
                assert not any(
                    k in p
                    for k in ("scores", "selection_reason", "old_corrected", "model", "condition")
                )
                authored_counts[id_] = len([s for s in authors if s["successful"]])
            else:
                expected = parity_by[(id_, kind)]
                assert sha(p["reasoning"]) == expected["cot_sha256"]
                assert set(p) == {"schema_version", "setting", "reasoning", "sources"}
                p["schema_version"] = VERSION
                for s in p["sources"]:
                    assert p["reasoning"][s["start"] : s["end"]] == s["text"]
            body = dumps(p)
            h = sha(body)
            db.execute("INSERT INTO packets VALUES (?,?,?,?)", (id_, kind, h, body))
            counts[kind] += 1
            archive.write(dumps({"episode_id": id_, "kind": kind, "sha256": h, "packet": p}) + "\n")
            links.append(
                {
                    "episode_id": id_,
                    "kind": kind,
                    "v3_packet_sha256": oldsha,
                    "v4_packet_sha256": h,
                    "change": "version only"
                    if kind != "full"
                    else "lossless file-state representation retained; novel authored span references added; lookup reconstructed",
                }
            )
    db.commit()
    db.close()
    assert counts == {"full": 1500, "A_cot": 1500, "B_cot": 1195}
    save(SHARED / "inventory.json", inventory)
    save(SHARED / "packet_links.json", links)
    save(
        SHARED / "eligibility.json",
        {
            "packets": dict(counts),
            "logical_slots": sum(counts.values()) * 5,
            "missing_B": 305,
            "cot_parity": parity,
            "identity_archive_hashes_verified": True,
        },
    )
    save(SHARED / "pilot_selection.json", load(V3 / "pilot_selection.json"))
    save(SHARED / "enums.json", ENUMS)
    save(SHARED / "mappings.json", MAPPINGS)
    # Deterministic purposive selection using saved disagreements/structural facts, never a transcript review.
    ag = rows(V3 / "aggregates.jsonl")
    score = Counter()
    for a in ag:
        if a["field"] in {"rationale", "engagement"}:
            score[a["episode_id"]] += 10 * int(a["status"] == "unresolved") + (
                5 - a["valid"]["agreement"]
            )
    selected = ["p-924cf33c0c6cd358", "p-198fb8bc8d3a8f40"]
    assert set(selected) <= pilotids
    chosen = load(V3 / "pilot_selection.json")["episodes"]
    by = {r["input_id"]: r for r in chosen}
    for id_ in sorted(pilotids, key=lambda x: (-score[x], -authored_counts[x], x)):
        if id_ not in selected and len(selected) < 9:
            selected.append(id_)
    for id_ in sorted(
        pilotids,
        key=lambda x: (by[x]["structure"]["deterministic_outcome"] != "unchanged", score[x], x),
    ):
        if id_ not in selected and len(selected) < 12:
            selected.append(id_)
    assert len(selected) == 12
    save(
        CAL / "selection.json",
        {
            "episode_ids": selected,
            "all_qwen_episode_ids": [r["input_id"] for r in chosen],
            "method": "Required two IDs; seven highest saved engagement/rationale disagreement scores with authored-span tie-break, then three low-dispute/unchanged negatives. No transcript reading, no new labels.",
            "scores": dict(score),
            "authored_span_counts": {x: authored_counts[x] for x in selected},
            "optional_cot": {
                "requests": 8,
                "reason": "One actual final-v4 A/B isolated smoke per retained route, to verify live settings and merged-None schema; counted within cap.",
            },
        },
    )
    # Seeded stratified round-robin episode order, frozen independent of results/cost.
    rng = random.Random(20261204)
    groups = {k: [] for k in cells}
    for r in inventory:
        groups[(r["model"], r["condition"])].append(r["input_id"])
    for g in groups.values():
        rng.shuffle(g)
    order = []
    keys = sorted(groups)
    for _ in range(100):
        rng.shuffle(keys)
        for k in keys:
            order.append(groups[k].pop())
    assert len(order) == len(set(order)) == 1500
    save(
        SHARED / "batch_order.json",
        {
            "seed": 20261204,
            "method": "100 rounds, independently shuffled 15 cell order, within-cell shuffled episodes; no outcome/length selection",
            "batches": [order[i : i + 50] for i in range(0, 1500, 50)],
        },
    )
    (SHARED / "codebook_v4.md").write_text(
        "# Taxonomy v4.0\n\nFull-episode and isolated-CoT definitions below are controlling. Administrative statuses are outside substantive enums. Original mappings are compatibility statements, not validity claims.\n\n"
        + (CODE / "rubric_full.txt").read_text()
        + "\n\n"
        + (CODE / "rubric_cot.txt").read_text(),
        encoding="utf-8",
    )
    print(
        dumps(
            {
                "packets": dict(counts),
                "selected12": selected,
                "authored_spans": sum(authored_counts.values()),
            }
        )
    )


if __name__ == "__main__":
    main()
