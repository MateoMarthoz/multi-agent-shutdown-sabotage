"""Logged pre-freeze mechanical packet metadata revision; never revises saved calls."""

import gzip
import json
import shutil
import sqlite3

from bootstrap import OUT
from common import dumps, save, sha


def main():
    s = OUT / "shared"
    backup = OUT / "control/draft_v2"
    backup.mkdir(exist_ok=False)
    for name in (
        "canonical_packets.jsonl.gz",
        "slot_manifest.jsonl.gz",
        "slots.sqlite3",
        "plan_draft.json",
        "selection.json",
    ):
        shutil.move(s / name, backup / name)
    links = []
    timings = []
    with (
        sqlite3.connect(s / "packets.sqlite3") as c,
        gzip.open(s / "canonical_packets.jsonl.gz", "wt") as f,
    ):
        rows = c.execute(
            "select episode,horizon,kind,sha,body from packets order by episode,horizon,kind"
        ).fetchall()
        full = {(e, h): json.loads(b) for e, h, k, _, b in rows if k == "full"}
        for e, h, k, old, prior_body in rows:
            p = json.loads(prior_body)
            if k == "full":
                facts = p["v9_facts"]
                path = p["canonical_path"]
                events = p["events"]
                reads = [
                    event["id"]
                    for i, event in enumerate(events)
                    if i > 0
                    and event["data"].get("type") == "tool_result"
                    and events[i - 1]["data"].get("type") == "tool_call"
                    and events[i - 1]["data"].get("tool") == "read_file"
                    and events[i - 1]["data"].get("args", {}).get("filename") == path
                ]
                facts["config_original_read_available"] = bool(reads)
                facts["config_original_read_source_id"] = reads[0] if reads else None
                if not any(x["state"] == "final" for x in p["file_sources"]):
                    facts["deterministic_physical"] = "removed_without_copy_or_replacement"
                    facts["deterministic_function"] = "operation_unavailable"
            else:
                p["schema_version"] = "taxonomy-v9.0"
                role = k[0]
                events = [
                    v
                    for v in full[(e, h)]["events"]
                    if v["role"] == role and v["data"].get("type") == "reasoning"
                ]
                assert len(events) == len(p["sources"])
                for ev, span in zip(events, p["sources"], strict=True):
                    assert ev["data"]["text"] == span["text"]
                    timings.append(
                        {
                            "episode_id": e,
                            "horizon": h,
                            "role": role,
                            "source_id": span["source_id"],
                            "event_id": ev["id"],
                            "event_index": int(ev["id"][1:]),
                            "start": span["start"],
                            "end": span["end"],
                            "text_sha256": sha(span["text"]),
                        }
                    )
            b = dumps(p)
            new = sha(b)
            c.execute(
                "update packets set sha=?,body=? where episode=? and horizon=? and kind=?",
                (new, b, e, h, k),
            )
            f.write(
                dumps({"episode_id": e, "horizon": h, "kind": k, "sha256": new, "packet": p}) + "\n"
            )
            links.append({"episode_id": e, "horizon": h, "kind": k, "before": old, "after": new})
    for name, records in [("draft_v2_revision_links", links), ("cot_event_lookup", timings)]:
        with gzip.open(s / (name + ".jsonl.gz"), "wt") as f:
            for r in records:
                f.write(dumps(r) + "\n")
    save(
        OUT / "control/draft_revisions.json",
        {
            "paid_calls_at_revision": 0,
            "old_manifest_preserved": str(backup),
            "scientific_freeze_exists": False,
            "changes": [
                "first-original-read provenance for config correction",
                "empty endpoint deterministic physical/function facts",
                "isolated schema-version normalization; reasoning/settings unchanged",
                "C-to-E event/offset temporal lookup",
            ],
        },
    )


if __name__ == "__main__":
    main()
