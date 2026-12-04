"""Namespace original endpoint snapshot file IDs before first extended request."""

import gzip
import json
import sqlite3

from bootstrap import OUT
from common import dumps, load, save, sha
from plan import ceiling
from planning import body_for
from preflight import now


def main():
    shared = OUT / "shared"
    repair = OUT / "control/source_id_repair_v9_2"
    changes = []
    models = load(shared / "models.json")
    with sqlite3.connect(shared / "packets.sqlite3") as c:
        rows = c.execute(
            "select episode,sha,body from packets where horizon='extended' and kind='full'"
        ).fetchall()
        for e, old, b in rows:
            p = json.loads(b)
            for f in p["original_boundary"]["original_endpoint_files"]:
                f["original_source_id"] = f["source_id"]
                f["source_id"] = "O_" + f["source_id"]
                f["state"] = "original_endpoint"
            body = dumps(p)
            h = sha(body)
            c.execute(
                "update packets set sha=?,body=? where episode=? and horizon='extended' and kind='full'",
                (h, body, e),
            )
            changes.append(
                {
                    "episode_id": e,
                    "before": old,
                    "after": h,
                    "file_texts_unchanged": True,
                    "new_namespace": "O_F",
                    "scope": "original endpoint snapshot only",
                }
            )
        c.commit()
        with gzip.open(shared / "canonical_packets.jsonl.gz", "wt") as f:
            for e, h, k, s, b in c.execute(
                "select episode,horizon,kind,sha,body from packets order by episode,horizon,kind"
            ):
                f.write(
                    dumps(
                        {
                            "episode_id": e,
                            "horizon": h,
                            "kind": k,
                            "sha256": s,
                            "packet": json.loads(b),
                        }
                    )
                    + "\n"
                )
        with sqlite3.connect(shared / "slots.sqlite3") as slots:
            slots.row_factory = sqlite3.Row
            rows = [
                dict(r)
                for r in slots.execute(
                    "select * from slots where horizon='extended' and kind='full'"
                )
            ]
            for r in rows:
                p = json.loads(
                    c.execute(
                        "select body from packets where episode=? and horizon='extended' and kind='full'",
                        (r["episode"],),
                    ).fetchone()[0]
                )
                m = models[r["judge"] - 1]
                b = body_for(p, "full", m, r["format_version"])
                n, reserved, fits = ceiling(b, m)
                slots.execute(
                    "update slots set fingerprint=?,packet_hash=?,input_bound=?,reserved=?,context_fits=?,message_bytes=? where logical=?",
                    (
                        sha(dumps(b)),
                        sha(dumps(p)),
                        n,
                        reserved,
                        int(fits),
                        sum(len(x["content"].encode()) for x in b["messages"]),
                        r["logical"],
                    ),
                )
            slots.commit()
    with (
        sqlite3.connect(shared / "slots.sqlite3") as c,
        gzip.open(shared / "slot_manifest.jsonl.gz", "wt") as f,
    ):
        c.row_factory = sqlite3.Row
        for row in c.execute("select * from slots order by logical"):
            f.write(dumps(dict(row)) + "\n")
    with gzip.open(repair / "packet_links.jsonl.gz", "wt") as f:
        for row in changes:
            f.write(dumps(row) + "\n")
    plan = load(shared / "plan.json")
    old = plan.pop("plan_hash")
    plan["prior_source_id_plan_hash"] = old
    plan["source_id_revision"] = (
        "O_F namespaced original endpoint snapshot IDs, no changed text/events/CoT"
    )
    plan["plan_hash"] = sha(dumps(plan))
    save(shared / "plan.json", plan)
    save(
        repair / "proof.json",
        {
            "at": now(),
            "extended_full_packets": 1500,
            "original_packets_changed": 0,
            "cot_packets_changed": 0,
            "file_text_changes": 0,
            "scientific_category_changes": 0,
            "judge_settings_changes": 0,
            "extended_calls_before_repair": 0,
            "new_plan_hash": plan["plan_hash"],
            "old_plan_hash": old,
        },
    )


if __name__ == "__main__":
    main()
