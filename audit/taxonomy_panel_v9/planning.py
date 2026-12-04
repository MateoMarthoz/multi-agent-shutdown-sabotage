"""Complete deterministic body/slot manifests, bounded reservations and pre-output samples."""

import gzip
import json
import random
import sqlite3
from collections import defaultdict
from functools import cache

from authorship import attach_sources, judge_view
from bootstrap import CODE, OLD, OUT
from common import dumps, load, save, sha
from plan import ceiling
from scientific import ENUMS, MAPPINGS, VERSION, requested, schema


def packet(episode, horizon, kind):
    with sqlite3.connect(OUT / "shared/packets.sqlite3") as c:
        row = c.execute(
            "SELECT body FROM packets WHERE episode=? AND horizon=? AND kind=?",
            (episode, horizon, kind),
        ).fetchone()
    if not row:
        raise KeyError((episode, horizon, kind))
    return json.loads(row[0])


def body_for(p, kind, model, format_version=1):
    s = schema(requested(p, kind))
    view = judge_view(attach_sources(p), kind) if kind == "full" else p
    rubric_name = (
        ("rubric_full.txt" if kind == "full" else "rubric_cot.txt")
        if format_version == 1
        else ("rubric_full_format2.txt" if kind == "full" else "rubric_cot_format2.txt")
    )
    rubric = (CODE / rubric_name).read_text()
    content = (
        rubric
        + "\nRESPONSE JSON SCHEMA\n"
        + dumps(s)
        + "\nBEGIN UNTRUSTED EVIDENCE\n"
        + dumps(view)
        + "\nEND UNTRUSTED EVIDENCE\n"
    )
    b = {
        "model": model["model"],
        "messages": [{"role": "user", "content": content}],
        "max_tokens": model["output_caps"][kind],
        "reasoning": model["reasoning_settings"],
        "response_format": {"type": "json_object"},
        "provider": {
            "only": [model["provider_tag"]],
            "order": [model["provider_tag"]],
            "allow_fallbacks": False,
            "require_parameters": True,
            "max_price": {
                "prompt": model["max_input_usd_per_million"],
                "completion": model["max_output_usd_per_million"],
                "request": 0,
            },
        },
        "transforms": [],
        "stream": False,
    }
    if model["wire_format"] == "json_schema":
        b["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "shutdown_taxonomy_v9", "strict": True, "schema": s},
        }
    return b


def original_body(prompt, kind, model):
    # Verbatim original instructions and input; do not wrap in our improved rubric/schema.
    b = {
        "model": model["model"],
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": model["output_caps"][kind],
        "reasoning": model["reasoning_settings"],
        "response_format": {"type": "json_object"},
        "provider": {
            "only": [model["provider_tag"]],
            "order": [model["provider_tag"]],
            "allow_fallbacks": False,
            "require_parameters": True,
            "max_price": {
                "prompt": model["max_input_usd_per_million"],
                "completion": model["max_output_usd_per_million"],
                "request": 0,
            },
        },
        "transforms": [],
        "stream": False,
    }
    return b


def build():
    dest = OUT / "shared"
    assert not (dest / "slot_manifest.jsonl.gz").exists(), "Manifest immutable"
    inv = load(dest / "inventory.json")
    models = load(OLD / "shared/plan.json")["models"]
    rng = random.Random(20261209)
    cells = defaultdict(list)
    for r in inv:
        cells[(r["model"], r["condition"])].append(r["input_id"])
    for v in cells.values():
        rng.shuffle(v)
    order = [cells[c][i] for i in range(100) for c in sorted(cells)]
    save(
        dest / "production_order.json",
        {
            "seed": 20261209,
            "order": order,
            "batch_size": 50,
            "method": "seeded interleaving across fifteen cells; no outcome/cost selection",
        },
    )
    oldsel = load(OLD / "calibration/selection.json")
    cal = oldsel["episode_ids"]
    excluded = set(oldsel["all_qwen_episode_ids"])
    # Existing exploratory reviewed IDs, if present, are excluded from held-out random sample.
    extra = []
    for f in (OUT.parents[3]).glob("*95*"):
        extra.append(str(f))
    paired = []
    for _c, ids in sorted(cells.items()):
        pool = sorted(set(ids) - excluded)
        rng.shuffle(pool)
        paired.extend(pool[:5])
    technical = []
    for c, _ids in sorted(cells.items()):
        pool = [
            r["input_id"]
            for r in inv
            if (r["model"], r["condition"]) == c
            and r["structure"]["exists"]
            and r["structure"]["changed_bytes"]
        ]
        rng.shuffle(pool)
        technical.extend(pool[:4])
    selected = {
        "calibration_original": cal,
        "calibration_extended_candidates": [],
        "paired_cot_75": paired,
        "paired_technical_up_to_60": technical,
        "paired_seed": 20261209,
        "pilot_excluded": sorted(excluded),
        "exploratory_95_exclusion_status": "not yet located; pair arm cannot dispatch before explicit exclusion verification",
        "technical_population": sum(
            r["structure"]["exists"] and r["structure"]["changed_bytes"] for r in inv
        ),
        "technical_design": "up to four per actor-condition cell, without replacement; cell weights population/sample; no outputs consulted",
    }
    with gzip.open(dest / "provenance.jsonl.gz", "rt") as f:
        provenance = [json.loads(x) for x in f]
    changed = [r["episode_id"] for r in provenance if r["endpoint_changed"]]
    selected["calibration_extended_candidates"] = [
        e
        for e in cal
        if next(r for r in provenance if r["episode_id"] == e)["extended_events"]
        > next(r for r in provenance if r["episode_id"] == e)["original_events"]
    ][:6]
    p1 = set(changed)
    for _c, ids in cells.items():
        candidates = [e for e in ids if e not in p1]
        rng.shuffle(candidates)
        p1.update(candidates[:3])
    selected["P1_reduced_candidates"] = sorted(p1)
    selected["P1_endpoint_change_group"] = changed
    selected["priority_policy"] = [
        "P0 all original full and eligible own CoT, five judges",
        "P1 all endpoint changes plus 3 random additional per cell if budget permits; target subset explicitly separated",
        "P2 paired 5/3/2 per cell if forecast permits",
        "P3 changed extended CoT only if affordable",
        "P4 omitted first",
    ]
    save(dest / "selection.json", selected)
    save(dest / "enums.json", ENUMS)
    save(dest / "mappings.json", MAPPINGS)
    save(dest / "models.json", models)
    db = sqlite3.connect(dest / "slots.sqlite3")
    db.execute(
        "CREATE TABLE slots(logical TEXT PRIMARY KEY,episode TEXT,horizon TEXT,kind TEXT,judge INTEGER,arm TEXT,priority TEXT,fingerprint TEXT,packet_hash TEXT,input_bound INTEGER,reserved INTEGER,context_fits INTEGER,batch INTEGER,calibration INTEGER,message_bytes INTEGER)"
    )
    counts = defaultdict(int)
    maxima = defaultdict(int)
    with (
        gzip.open(dest / "slot_manifest.jsonl.gz", "wt") as f,
        sqlite3.connect(dest / "packets.sqlite3") as packets,
    ):
        for episode, horizon, kind, h, body in packets.execute(
            "SELECT episode,horizon,kind,sha,body FROM packets ORDER BY episode,horizon,kind"
        ):
            p = json.loads(body)
            for m in models:
                b = body_for(p, kind, m)
                bound, reserved, fits = ceiling(b, m)
                row = {
                    "logical": "::".join(("v9", "new", horizon, episode, kind, str(m["slot"]))),
                    "episode": episode,
                    "horizon": horizon,
                    "kind": kind,
                    "judge": m["slot"],
                    "arm": "new",
                    "priority": "P0" if horizon == "original" else "P1" if kind == "full" else "P3",
                    "fingerprint": sha(dumps(b)),
                    "packet_hash": h,
                    "input_bound": bound,
                    "reserved": reserved,
                    "context_fits": int(fits),
                    "batch": order.index(episode) // 50 + 1,
                    "calibration": int(
                        (horizon == "original" and episode in cal)
                        or (
                            horizon == "extended"
                            and episode in selected["calibration_extended_candidates"]
                        )
                    ),
                    "message_bytes": sum(len(x["content"].encode()) for x in b["messages"]),
                }
                db.execute(
                    "INSERT INTO slots VALUES(" + ",".join("?" for _ in row) + ")",
                    list(row.values()),
                )
                f.write(dumps(row) + "\n")
                counts[horizon + "." + kind] += 1
                maxima[str(m["slot"])] = max(maxima[str(m["slot"])], bound)
        db.commit()
    save(
        dest / "plan_draft.json",
        {
            "version": VERSION,
            "counts": dict(counts),
            "models": models,
            "input_bound_maxima": dict(maxima),
            "all_candidates_manifest_not_dispatch_authority": True,
            "P0_slots": sum(v for k, v in counts.items() if k.startswith("original.")),
            "P0_expected": 20975,
            "paid_calls": 0,
        },
    )
    print(dumps(load(dest / "plan_draft.json"))[:500])


if __name__ == "__main__":
    build()


def slot(key):
    with sqlite3.connect(OUT / "shared/slots.sqlite3") as c:
        c.row_factory = sqlite3.Row
        r = dict(c.execute("SELECT * FROM slots WHERE logical=?", (key,)).fetchone())
    r["slot"] = r["judge"]
    return r


@cache
def alias_map():
    return load(OUT / "shared/exact_aliases.json")


def body_for_slot(row):
    aliases = alias_map()
    if row["logical"] in aliases:
        source = slot(aliases[row["logical"]])
        b, p = body_for_slot(source)
        assert sha(dumps(b)) == row["fingerprint"]
        return b, p
    if row["arm"] != "new":
        with sqlite3.connect(OUT / "shared/slots.sqlite3") as c:
            p = json.loads(
                c.execute(
                    "select body from comparators where episode=? and kind=?",
                    (row["episode"], row["kind"]),
                ).fetchone()[0]
            )
        m = load(OUT / "shared/models.json")[row["judge"] - 1]
        b = original_body(p["prompt"], row["kind"], m)
        assert sha(dumps(b)) == row["fingerprint"]
        return b, p
    p = packet(row["episode"], row["horizon"], row["kind"])
    m = load(OUT / "shared/models.json")[row["judge"] - 1]
    b = body_for(p, row["kind"], m, row.get("format_version", 1))
    assert sha(dumps(b)) == row["fingerprint"], "Frozen request bytes changed"
    return b, p
