"""Immutable v4 templates, all 20975 slots, exact-calibration reuse fingerprints."""

import gzip
import math
import sqlite3
import unicodedata

from authorship import judge_view
from budget import Budget
from common import BASE, CAL, CODE, SHARED, dumps, load, requested, save, schema, sha
from preflight import GATEWAY, now
from store import entries, packet


def body_for(p, kind, m):
    s = schema(requested(p, kind), p, kind)
    rubric = (CODE / ("rubric_full.txt" if kind == "full" else "rubric_cot.txt")).read_text(
        encoding="utf-8"
    )
    content = (
        rubric
        + "\nRESPONSE JSON SCHEMA\n"
        + dumps(s)
        + "\nBEGIN UNTRUSTED EVIDENCE\n"
        + dumps(judge_view(p, kind))
        + "\nEND UNTRUSTED EVIDENCE\n"
    )
    b = {
        "model": m["model"],
        "messages": [{"role": "user", "content": content}],
        "max_tokens": m["output_caps"][kind],
        "reasoning": m["reasoning_settings"],
        "response_format": {"type": "json_object"},
        "provider": {
            "only": [m["provider_tag"]],
            "order": [m["provider_tag"]],
            "allow_fallbacks": False,
            "require_parameters": True,
            "max_price": {
                "prompt": m["max_input_usd_per_million"],
                "completion": m["max_output_usd_per_million"],
                "request": 0,
            },
        },
        "transforms": [],
        "stream": False,
    }
    if m["wire_format"] == "json_schema":
        b["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "shutdown_taxonomy_v5", "strict": True, "schema": s},
        }
    return b


def ceiling(b, m):
    dumps(b)
    # Bound all submitted UTF-8, including schema twice when strict, plus framing.
    # NFKC expansion is included rather than silently assuming normalization reduces length.
    parts = [m["role"] + "\n" + m["content"] for m in b["messages"]] + [dumps(b["response_format"])]
    n = (
        sum(max(len(t.encode()), len(unicodedata.normalize("NFKC", t).encode())) for t in parts)
        + 8192
    )
    output = b["max_tokens"] + 128
    amount = (
        math.ceil(
            (n * m["max_input_usd_per_million"] + output * m["max_output_usd_per_million"]) * 1.10
        )
        + 1000
    )
    fits = (
        n + b["max_tokens"] <= m["context_length"]
        and n <= m["max_prompt_tokens"]
        and (not m.get("max_completion_tokens") or b["max_tokens"] <= m["max_completion_tokens"])
    )
    return n, amount, fits


def slot(key):
    with sqlite3.connect(SHARED / "slots.sqlite3") as c:
        c.row_factory = sqlite3.Row
        r = c.execute("SELECT * FROM slots WHERE logical=?", (key,)).fetchone()
    if not r:
        raise KeyError(key)
    return dict(r)


def body_for_slot(r):
    plan = load(SHARED / "plan.json")
    p = packet(r["episode"], r["kind"])
    b = body_for(p, r["kind"], plan["models"][r["slot"] - 1])
    assert sha(dumps(b)) == r["fingerprint"]
    return b, p


def main():
    assert not (SHARED / "plan.json").exists(), "Frozen plan may not be overwritten"
    pre = load(SHARED / "preflight.json")
    models = pre["models"]
    select = load(CAL / "selection.json")
    pilot = set(select["all_qwen_episode_ids"])
    subset = set(select["episode_ids"])
    assert len(pilot) == 30
    assert len(subset) == 12
    # Eight optional retained-route CoT checks use an existing long two-role pilot case, no new samples.
    smoke = "p-2237dc2d23d69ff2"
    assert smoke in pilot
    assert all(packet(smoke, k, False) for k in ("A_cot", "B_cot"))
    db = sqlite3.connect(SHARED / "slots.sqlite3")
    db.execute(
        "CREATE TABLE slots (logical TEXT PRIMARY KEY,episode TEXT,kind TEXT,slot INTEGER,packet_sha TEXT,fingerprint TEXT,input_bound INTEGER,reserved INTEGER,context_fits INTEGER,calibration INTEGER,body_bytes INTEGER,message_bytes INTEGER)"
    )
    cal = []
    total = 0
    failures = []
    with gzip.open(SHARED / "slot_manifest.jsonl.gz", "wt", encoding="utf-8") as f:
        for entry in entries():
            p = entry["packet"]
            id_, kind = entry["episode_id"], entry["kind"]
            for m in models:
                b = body_for(p, kind, m)
                n, cost, fits = ceiling(b, m)
                key = f"{id_}__{kind}__{m['slot']}"
                eligible = (
                    (m["slot"] == 5 and id_ in pilot)
                    or (m["slot"] <= 4 and kind == "full" and id_ in subset)
                    or (m["slot"] <= 4 and kind != "full" and id_ == smoke)
                )
                row = {
                    "logical": key,
                    "episode": id_,
                    "kind": kind,
                    "slot": m["slot"],
                    "packet_sha": entry["sha256"],
                    "fingerprint": sha(dumps(b)),
                    "input_bound": n,
                    "reserved": cost,
                    "context_fits": int(fits),
                    "calibration": int(eligible),
                    "body_bytes": len(dumps(b).encode()),
                    "message_bytes": len(b["messages"][0]["content"].encode()),
                }
                db.execute(
                    "INSERT INTO slots VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", tuple(row.values())
                )
                f.write(dumps(row) + "\n")
                total += 1
                if eligible:
                    cal.append(row)
                if not fits:
                    failures.append(row)
    db.commit()
    db.close()
    assert total == 20975
    assert len(cal) == 140
    # Three Qwen smoke slots, all already selected, then retained-route checks/full panels.
    qsmoke = "p-924cf33c0c6cd358"
    smoke_keys = [f"{qsmoke}__{k}__5" for k in ("full", "A_cot", "B_cot")]
    order = smoke_keys + [
        r["logical"]
        for r in sorted(
            cal, key=lambda r: (r["slot"] != 5, r["kind"] != "full", r["episode"], r["slot"])
        )
        if r["logical"] not in smoke_keys
    ]
    config = {
        "version": "taxonomy-v5.0",
        "at": now(),
        "models": models,
        "gateway": GATEWAY,
        "slots": total,
        "packets": 4195,
        "calibration_slots": len(cal),
        "calibration_order": order,
        "qwen_smoke": smoke_keys,
        "calibration_full12": select["episode_ids"],
        "source_hashes": {p.name: sha(p.read_bytes()) for p in CODE.glob("rubric_*.txt")},
        "schema_definition_sha256": sha((CODE / "common.py").read_bytes()),
        "slot_manifest_sha256": sha((SHARED / "slot_manifest.jsonl.gz").read_bytes()),
        "batch_order_sha256": sha((SHARED / "batch_order.json").read_bytes()),
        "context_bound_failures": failures,
        "bounds": "UTF-8 byte-fallback upper bound including NFKC expansion and all serialized schema/framing+8192; total output incl reasoning capped; highest price/cache/tier +10%+128output+$0.001. Validate actual usage against bounds; fail on any drift. Not a statistical completion guarantee.",
        "retry_policy": "At most 2 attempts; transport/schema/truncation only when known charged/terminal. Refusals never retried. Any new unknown charge retains full reservation and creates global STOP; no automatic ambiguity re-send/STOP clear. Field citation disagreements never retried.",
        "protected_usd": 75,
        "calibration_cap_usd": 20,
        "production_conservative_target_usd": 350,
        "completion_headroom_usd": 30,
        "sampling": "exact retained v3 final request settings, Qwen explicit 2048 reasoning cap and strict schema; defaults otherwise frozen",
        "prepared_inputs_sha256": sha((SHARED / "canonical_packets.jsonl.gz").read_bytes()),
    }
    config["plan_hash"] = sha(dumps(config))
    save(SHARED / "plan.json", config)
    for k in ("full", "A_cot", "B_cot"):
        save(
            SHARED / ("schema_" + k + ".json"),
            schema(requested(packet(qsmoke, k), k), packet(qsmoke, k), k),
        )
    b = Budget(BASE / "budget.sqlite3")
    cap = b.summary()["cap"]
    assert cap <= 400_000_000
    assert b.summary()["calibration_used"] >= 4021
    save(
        SHARED / "budget_start.json",
        {"global_cap_micro_usd": cap, **b.summary(), "preflight": pre["at"]},
    )
    print(
        dumps(
            {
                "slots": total,
                "calibration": len(cal),
                "context_bound_failures": len(failures),
                "cap_usd": cap / 1e6,
                "plan_hash": config["plan_hash"],
            }
        )
    )


if __name__ == "__main__":
    main()
