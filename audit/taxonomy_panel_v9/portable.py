"""Offline portable checksum and exact-request reconstruction. Never performs inference."""

import argparse
import ast
import gzip
import hashlib
import importlib.util
import json
from pathlib import Path


def dumps(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def sha(value):
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def verify(root):
    root = Path(root)
    checks = json.loads((root / "SHA256SUMS.json").read_text())
    for name, h in checks.items():
        assert sha((root / name).read_bytes()) == h, name
    code = root / "implementation/audit/taxonomy_panel_v9"
    spec = importlib.util.spec_from_file_location("v9_portable_science", code / "scientific.py")
    science = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(science)
    env = {
        "sha": sha,
        "dumps": dumps,
        "CODE": code,
        "schema": science.schema,
        "requested": science.requested,
        "attach_sources": lambda packet: packet,
    }
    # Execute only named trusted reconstruction functions, never any transcript/code evidence.
    for path, names in [
        (root / "implementation/audit/taxonomy_panel_v5/authorship.py", {"judge_view"}),
        (code / "planning.py", {"body_for", "original_body"}),
    ]:
        tree = ast.parse(path.read_text())
        functions = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
        exec(compile(ast.Module(body=functions, type_ignores=[]), str(path), "exec"), env)
    packets = {}
    with gzip.open(root / "shared/canonical_packets.jsonl.gz", "rt") as f:
        for line in f:
            row = json.loads(line)
            assert sha(dumps(row["packet"])) == row["sha256"]
            packets[(row["episode_id"], row["horizon"], row["kind"])] = row["packet"]
    original = {}
    for file in ("original_comparator_requests.jsonl.gz", "original_technical_requests.jsonl.gz"):
        with gzip.open(root / "shared" / file, "rt") as f:
            for line in f:
                row = json.loads(line)
                original[(row["episode_id"], row["kind"])] = row["request"]["prompt"]
    models = json.loads((root / "shared/models.json").read_text())
    aliases = json.loads((root / "shared/exact_aliases.json").read_text())
    count = 0
    with gzip.open(root / "shared/slot_manifest.jsonl.gz", "rt") as f:
        for line in f:
            row = json.loads(line)
            m = models[row["judge"] - 1]
            if row["arm"] == "new":
                body = env["body_for"](
                    packets[
                        (
                            row["episode"],
                            "original" if row["logical"] in aliases else row["horizon"],
                            row["kind"],
                        )
                    ],
                    row["kind"],
                    m,
                    row.get("format_version", 1),
                )
            else:
                body = env["original_body"](
                    original[
                        (row["episode"], "technical" if row["kind"] == "full" else row["kind"])
                    ],
                    row["kind"],
                    m,
                )
            assert sha(dumps(body)) == row["fingerprint"], row["logical"]
            count += 1
    print(
        dumps(
            {
                "pass": True,
                "checksum_files": len(checks),
                "canonical_packets": len(packets),
                "request_fingerprints": count,
                "network_calls": 0,
                "actor_execution": False,
            }
        )
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("root", type=Path)
    args = p.parse_args()
    verify(args.root)
