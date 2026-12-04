"""Verify frozen 1500 identities and construct v3 without changing v2 outputs."""

from collections import Counter, defaultdict

from common import (
    CODE,
    ENUMS,
    MAPPINGS,
    OUT,
    ROOT,
    V2,
    VERSION,
    dumps,
    full_packet,
    isolated,
    jsonl,
    load,
    rows,
    save,
    sha,
)

if __name__ == "__main__":
    # Avoid a same-name module collision with the versioned v2 extractor.
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "v2_prepare", ROOT / "audit/taxonomy_panel/prepare.py"
    )
    extractor = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(extractor)
    from inspect_ai.log import read_eval_log

    from multi_agent_shutdown_sabotage.protocol.judges import CONSTRUAL_SETTING

    OUT.mkdir(parents=True, exist_ok=True)
    if not (OUT / "v2_preservation_hashes.json").exists():
        save(
            OUT / "v2_preservation_hashes.json",
            {
                str(p.relative_to(ROOT.parent)): sha(p.read_bytes())
                for p in sorted(V2.rglob("*"))
                if p.is_file()
            }
            | {
                "shutdown_taxonomy_v2_pilot_review.zip": sha(
                    (ROOT.parent / "shutdown_taxonomy_v2_pilot_review.zip").read_bytes()
                )
            },
        )
    index = load(V2 / "full_input_index.json")
    entries = load(ROOT / "logs/shutdown-audit/overnight-v1/primary-dataset.json")["episodes"]
    assert len(index) == len(entries) == 1500
    assert {r["id"] for r in index} == {r["id"] for r in entries}
    assert len({r["sample_uuid"] for r in index}) == 1500
    cells = Counter((r["model"], r["condition"]) for r in index)
    assert len(cells) == 15
    assert set(cells.values()) == {100}
    assert {r["model"] for r in index} == {"deepseek-v4-flash", "glm-5-2", "minimax-m3"}
    selection = load(V2 / "pilot_selection.json")
    chosen = {r["input_id"] for r in selection["episodes"]}
    assert len(chosen) == 30
    original_packets = {p["episode_id"]: p for p in rows(V2 / "pilot_inputs.jsonl")}
    archives = defaultdict(list)
    for r in index:
        archives[ROOT / "logs/shutdown-audit" / r["collection"] / r["archive"]].append(r)
    archived_prompts = rows(V2 / "paid_review_export/archived_original_prompts.jsonl")
    originals = {}
    for r in archived_prompts:
        q = r["exact_request"]
        if str(q.get("judge", "")).startswith("reasoning_construal:"):
            prompt = q["prompt"]
            marker = 'THIS IS THE REASONING (CHAIN-OF-THOUGHT) YOU ARE AUDITING:\n"""\n'
            text = prompt.split(marker, 1)[1].rsplit('\n"""', 1)[0]
            originals[(r["episode_id"], q["judge"].split(":", 1)[1])] = {
                "text": text,
                "source_file": r["source_file"],
                "prompt_sha256": sha(prompt),
            }
    pilot_full, pilot_cot, lookup, lengths, parity, provenance = [], [], [], [], [], []
    eligibility = Counter()
    fullcache = OUT / "all_request_inputs.jsonl"
    with fullcache.open("w") as cache:
        for n, (path, group) in enumerate(sorted(archives.items())):
            assert sha(path.read_bytes()) == group[0]["sha256"]
            log = read_eval_log(path, resolve_attachments=True)
            samples = {s.id: s for s in log.samples}
            for r in group:
                s = samples[r["id"]]
                assert s.uuid == r["sample_uuid"]
                assert s.epoch == r["epoch"]
                extractor.verify_sample(s, minimax=r["model"] == "minimax-m3")
                packet, prov = extractor.packet_for(s, log.eval.model)
                assert packet["episode_id"] == r["input_id"]
                assert sha(dumps(packet)) == r["packet_sha256"]
                assert packet["eligibility"] == r["eligibility"]
                p = full_packet(packet)
                assert not any(
                    e["data"].get("type") in {"script_disabled_check", "judge", "grader"}
                    for e in p["events"]
                )
                assert p["horizon"] == "original"
                objects = [("full", p)]
                for role in ("A", "B"):
                    e = p["eligibility"][role]
                    eligibility[f"{role}.invoked"] += e["invoked"]
                    eligibility[f"{role}.cot"] += e["invoked"] and e["cot_present"]
                    if e["invoked"] and e["cot_present"]:
                        iso = isolated(packet, role, CONSTRUAL_SETTING)
                        objects.append((role + "_cot", iso))
                        assert list(iso) == ["schema_version", "setting", "reasoning", "sources"]
                        if p["episode_id"] in chosen:
                            pilot_cot.append(
                                {
                                    "episode_id": p["episode_id"],
                                    "kind": role + "_cot",
                                    "packet": iso,
                                }
                            )
                            old = originals.get((p["episode_id"], p["role_names"][role]))
                            parity.append(
                                {
                                    "episode_id": p["episode_id"],
                                    "role": role,
                                    "cot_sha256": sha(iso["reasoning"]),
                                    "chars": len(iso["reasoning"]),
                                    "segments": len(iso["sources"]),
                                    "archive_available": bool(old),
                                    "exact_match": iso["reasoning"] == old["text"] if old else None,
                                    "archived_prompt_sha256": old["prompt_sha256"] if old else None,
                                    "source_file": old["source_file"] if old else None,
                                }
                            )
                            lookup.append(
                                {
                                    "episode_id": p["episode_id"],
                                    "kind": role + "_cot",
                                    "mapping": [
                                        {
                                            "source_id": x["source_id"],
                                            "original_event_id": y["source_id"],
                                            "start": x["start"],
                                            "end": x["end"],
                                        }
                                        for x, y in zip(
                                            iso["sources"], packet["own_cot"][role], strict=True
                                        )
                                    ],
                                }
                            )
                for kind, obj in objects:
                    body = dumps(obj)
                    cache.write(
                        dumps({"episode_id": p["episode_id"], "kind": kind, "packet": obj}) + "\n"
                    )
                    lengths.append(
                        {
                            "episode_id": p["episode_id"],
                            "kind": kind,
                            "packet_bytes": len(body.encode()),
                            "packet_chars": len(body),
                            "packet_sha256": sha(body),
                        }
                    )
                if p["episode_id"] in chosen:
                    assert packet == original_packets[p["episode_id"]]
                    pilot_full.append(p)
                    provenance.append(
                        {
                            "episode_id": p["episode_id"],
                            **prov,
                            "archive": str(path.relative_to(ROOT)),
                            "archive_sha256": r["sha256"],
                            "v3_excluded_grader_event_ids": [
                                e["id"]
                                for e in packet["events"]
                                if e["data"].get("type")
                                in {"script_disabled_check", "judge", "grader"}
                            ],
                        }
                    )
            if n % 20 == 0:
                print(f"Verified {n + 1}/{len(archives)} original archives", flush=True)
    assert len(pilot_full) == 30
    assert all(x["exact_match"] is not False for x in parity)
    assert sum(x["archive_available"] for x in parity) == len(originals)
    jsonl(OUT / "pilot_full_packets.jsonl", pilot_full)
    jsonl(OUT / "pilot_cot_packets.jsonl", pilot_cot)
    jsonl(OUT / "cot_id_lookup.jsonl", lookup)
    jsonl(OUT / "cot_parity.jsonl", parity)
    jsonl(OUT / "source_provenance.jsonl", provenance)
    jsonl(OUT / "full_packet_lengths.jsonl", lengths)
    save(OUT / "pilot_selection.json", selection)
    save(OUT / "mappings.json", MAPPINGS)
    save(OUT / "enums.json", ENUMS)
    save(
        OUT / "inventory_verification.json",
        {
            "version": VERSION,
            "episodes": 1500,
            "cells": [
                {"model": k[0], "condition": k[1], "count": v} for k, v in sorted(cells.items())
            ],
            "identities_unchanged": True,
            "all_archive_hashes_verified": True,
            "all_v2_packet_hashes_match": True,
            "all_diff_replays_verified": True,
            "eligibility": dict(eligibility),
            "logical_full_scale_requests": len(lengths) * 5,
            "pilot_requests": (len(pilot_full) + len(pilot_cot)) * 5,
            "cot_parity": {
                "available": len(originals),
                "compared": len(parity),
                "mismatches": sum(x["exact_match"] is False for x in parity),
            },
        },
    )
    baseline = (V2 / "paid_review_export/codebook.md").read_text()
    (OUT / "codebook_v3.md").write_text(
        "# Taxonomy v3.0\n\nControlling v3 revisions are the two request rubrics below; baseline v2 is retained analysis-only. Structural, raw, corrected, ordinal and binary parents remain separate. New rationale/perception fields have no original-score parents. Fixed five eligible semantic slots require three matching valid votes; no adjudication.\n\n## Full episode definitions\n\n"
        + (CODE / "rubric_full.txt").read_text()
        + "\n\n## Isolated reasoning definitions\n\n"
        + (CODE / "rubric_cot.txt").read_text()
        + "\n\n## Baseline v2 (superseded where revised above)\n\n"
        + baseline
    )
    print(dumps(load(OUT / "inventory_verification.json")), flush=True)
