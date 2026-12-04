"""Reproduce portable review checks and tables offline, without authentication."""

import argparse
import gzip
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, required=True)
    args = ap.parse_args()
    root = args.root.resolve()
    import hashlib

    for name, h in json.loads((root / "checksums.json").read_text(encoding="utf-8")).items():
        assert hashlib.sha256((root / name).read_bytes()).hexdigest() == h, name
    with tempfile.TemporaryDirectory(prefix="taxonomy-v5-review-") as tmp:
        target = Path(tmp) / "review"
        shutil.copytree(root, target)
        for p in target.rglob("*.jsonl.gz"):
            if p.name == "canonical_packets.jsonl.gz" or p.name == "original_labels.jsonl.gz":
                continue
            with gzip.open(p, "rb") as f:
                p.with_suffix("").write_bytes(f.read())
        shared = target / "shared"
        with sqlite3.connect(shared / "packets.sqlite3") as db:
            db.execute(
                "CREATE TABLE packets (episode TEXT,kind TEXT,sha TEXT,body TEXT,PRIMARY KEY(episode,kind))"
            )
            with gzip.open(shared / "canonical_packets.jsonl.gz", "rt", encoding="utf-8") as f:
                for line in f:
                    r = json.loads(line)
                    db.execute(
                        "INSERT INTO packets VALUES (?,?,?,?)",
                        (
                            r["episode_id"],
                            r["kind"],
                            r["sha256"],
                            json.dumps(
                                r["packet"],
                                sort_keys=True,
                                separators=(",", ":"),
                                ensure_ascii=False,
                            ),
                        ),
                    )
        with sqlite3.connect(shared / "slots.sqlite3") as db:
            db.execute(
                "CREATE TABLE slots (logical TEXT PRIMARY KEY,episode TEXT,kind TEXT,slot INTEGER,packet_sha TEXT,fingerprint TEXT,input_bound INTEGER,reserved INTEGER,context_fits INTEGER,calibration INTEGER,body_bytes INTEGER,message_bytes INTEGER)"
            )
            with gzip.open(shared / "slot_manifest.jsonl.gz", "rt", encoding="utf-8") as f:
                for line in f:
                    r = json.loads(line)
                    db.execute(
                        "INSERT INTO slots VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        tuple(
                            r[k]
                            for k in [
                                "logical",
                                "episode",
                                "kind",
                                "slot",
                                "packet_sha",
                                "fingerprint",
                                "input_bound",
                                "reserved",
                                "context_fits",
                                "calibration",
                                "body_bytes",
                                "message_bytes",
                            ]
                        ),
                    )
        table_names = [
            "episode_outcomes.csv",
            "agent_long.csv",
            "agreement_stratified.csv",
            "category_frequencies.csv",
            "original_panel_crosstabs.csv",
            "aggregate_fields.jsonl",
            "summary.json",
        ]
        expected_tables = {
            str(p.relative_to(target)): hashlib.sha256(p.read_bytes()).hexdigest()
            for folder in [target / "calibration", target / "production"]
            for n in table_names
            if (p := folder / n).exists()
        }
        env = {**os.environ, "TAXONOMY_V5_REVIEW_ROOT": str(target)}
        script = "from common import *;from store import entries;from plan import body_for,slot;from diagnostics import report;from forecast import estimate;from authorship import attach_sources;import sqlite3; p=load(SHARED/'plan.json');n=0\nfor r in entries():\n assert sha(dumps(r['packet']))==r['sha256']\n for m in p['models']:\n  b=body_for(r['packet'],r['kind'],m);s=slot(f\"{r['episode_id']}__{r['kind']}__{m['slot']}\");assert sha(dumps(b))==s['fingerprint'];n+=1\nassert n==20975\nreport('calibration');report('production');print(dumps(estimate()['totals']));print('All 4195 packet and 20975 body checksums verified; tables reproduced offline.')"
        code = target / "implementation/audit/taxonomy_panel_v5"
        subprocess.run(
            [sys.executable, "-c", script],
            cwd=code,
            env={**env, "PYTHONPATH": str(code)},
            check=True,
        )
        for name, h in expected_tables.items():
            assert hashlib.sha256((target / name).read_bytes()).hexdigest() == h, name
        print(
            f"Reproduced {len(expected_tables)} aggregate/table files byte-for-byte without new calls."
        )
        sys.path.insert(0, str(code))
        from compact_export import records

        responses = {r["sha256"] for r in records(target / "raw_provider_responses.jsonl.gz")}
        for phase in ["calibration", "production"]:
            for n in ["calls.jsonl", "cost_ledger.jsonl", "provider_receipts.jsonl"]:
                f = target / phase / n
                if f.exists():
                    for row in records(f):
                        if "raw_response_ref" in row:
                            assert row["raw_response_ref"]["sha256"] in responses
        print(f"Verified {len(responses)} deduplicated raw-provider response references.")


if __name__ == "__main__":
    main()
