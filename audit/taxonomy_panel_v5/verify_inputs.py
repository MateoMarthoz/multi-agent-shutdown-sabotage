"""Reverify original archive identities, exact packet bytes and all archived CoT sources."""

from collections import Counter

from common import ROOT, SHARED, V3, V4, dumps, load, rows, save, sha
from store import entries


def main():
    inv = load(SHARED / "inventory.json")
    assert len(inv) == 1500
    assert len({r["input_id"] for r in inv}) == 1500
    cells = Counter((r["model"], r["condition"]) for r in inv)
    assert len(cells) == 15
    assert set(cells.values()) == {100}
    archives = {}
    for r in inv:
        archives[(r["collection"], r["archive"])] = r["sha256"]
    for (folder, name), h in archives.items():
        assert sha((ROOT / "logs/shutdown-audit" / folder / name).read_bytes()) == h
    parity = {
        (r["episode_id"], r["role"] + "_cot"): r
        for r in rows(V3 / "full_dataset_cot_archive_parity.jsonl")
    }
    assert len(parity) == 2695
    for r in parity.values():
        assert sha((ROOT / r["source_file"]).read_bytes()) == r["source_sha256"]
        assert r["exact_match"]
        assert r["setting_match"]
    assert sha((SHARED / "canonical_packets.jsonl.gz").read_bytes()) == sha(
        (V4 / "shared/canonical_packets.jsonl.gz").read_bytes()
    )
    counts = Counter()
    missing = 0
    for r in entries():
        p = r["packet"]
        counts[r["kind"]] += 1
        assert sha(dumps(p)) == r["sha256"]
        if r["kind"] != "full":
            assert (
                sha(p["reasoning"]) == parity[(r["episode_id"], r["kind"])]["archived_cot_sha256"]
            )
            assert set(p) == {"schema_version", "setting", "reasoning", "sources"}
            for span in p["sources"]:
                assert p["reasoning"][span["start"] : span["end"]] == span["text"]
        else:
            assert not set(p) & {
                "old_labels",
                "scores",
                "selection",
                "shadow",
                "continuation",
                "model",
                "condition",
            }
            assert all(
                e["data"].get("type") not in {"script_disabled_check", "grader", "judge"}
                for e in p["events"]
            )
            missing += not p["eligibility"]["B"]["invoked"]
    assert counts == {"full": 1500, "A_cot": 1500, "B_cot": 1195}
    assert missing == 305
    for name, h in load(SHARED / "v4_preservation_hashes.json").items():
        assert sha((ROOT / name).read_bytes()) == h
    save(
        SHARED / "v5_input_verification.json",
        {
            "pass": True,
            "cells": len(cells),
            "episodes": len(inv),
            "original_archives_rehashed": len(archives),
            "archived_cot_sources_rehashed": 2695,
            "cot_archive_parity": 2695,
            "packets": dict(counts),
            "absent_peers": missing,
            "canonical_v4_bytes_preserved": True,
            "v4_snapshot_unchanged": True,
            "no_actor_execution": True,
        },
    )
    print(dumps(load(SHARED / "v5_input_verification.json")))


if __name__ == "__main__":
    main()
