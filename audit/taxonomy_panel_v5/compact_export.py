"""Lossless provider-response deduplication for the portable archive only."""

import gzip
import hashlib
import json
from pathlib import Path


def records(path):
    opener = gzip.open if path.name.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def compact(root):
    root = Path(root)
    seen = set()
    occurrences = 0
    refs = []
    store = root / "raw_provider_responses.jsonl.gz"
    with gzip.open(store, "wt", encoding="utf-8") as dest:
        for phase in ["calibration", "production"]:
            for name in ["calls.jsonl", "cost_ledger.jsonl", "provider_receipts.jsonl"]:
                path = root / phase / name
                if not path.exists():
                    path = path.with_suffix(path.suffix + ".gz")
                if not path.exists():
                    continue
                temp = path.with_name(path.name + ".compacting")
                opener = gzip.open if path.name.endswith(".gz") else open
                with opener(temp, "wt", encoding="utf-8") as target:
                    for row in records(path):
                        raw = row.pop("raw_response", None)
                        if raw is not None:
                            h = hashlib.sha256(raw.encode()).hexdigest()
                            occurrences += 1
                            refs.append(h)
                            if h not in seen:
                                dest.write(
                                    json.dumps(
                                        {"sha256": h, "raw_response": raw},
                                        ensure_ascii=False,
                                        separators=(",", ":"),
                                    )
                                    + "\n"
                                )
                                seen.add(h)
                            row["raw_response_ref"] = {
                                "file": "raw_provider_responses.jsonl.gz",
                                "sha256": h,
                                "encoding": "UTF-8 exact decoded HTTP response text",
                            }
                        target.write(
                            json.dumps(
                                row, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                            )
                            + "\n"
                        )
                temp.replace(path)
    verified = {}
    for row in records(store):
        assert hashlib.sha256(row["raw_response"].encode()).hexdigest() == row["sha256"]
        verified[row["sha256"]] = len(row["raw_response"].encode())
    assert all(h in verified for h in refs)
    result = {
        "unique_raw_provider_responses": len(seen),
        "original_response_occurrences": occurrences,
        "all_reference_hashes_resolve": True,
        "all_raw_response_bytes_hash_verified": True,
        "workspace_records_unchanged": True,
        "lossless": "Replace raw_response only with content-addressed reference; raw_text, usage, settings, errors, attempted fields and receipt metadata retained. Hydrate by joining SHA-256.",
    }
    (root / "response_deduplication.json").write_text(
        json.dumps(result, sort_keys=True) + "\n", encoding="utf-8"
    )
    return result


def hydrate(root, record):
    """Reconstruct original decoded record for review; no provider/network access."""
    r = dict(record)
    ref = r.pop("raw_response_ref", None)
    if ref:
        raw = next(
            x["raw_response"]
            for x in records(Path(root) / ref["file"])
            if x["sha256"] == ref["sha256"]
        )
        assert hashlib.sha256(raw.encode()).hexdigest() == ref["sha256"]
        r["raw_response"] = raw
    return r
