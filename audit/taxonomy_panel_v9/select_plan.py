"""Pre-output held-out paired selection and budget-prioritised dispatch scope."""

import gzip
import json
import random
import sqlite3
from collections import defaultdict

from bootstrap import OLD, OUT, ROOT
from common import dumps, load, save, sha
from costing import forecast
from plan import ceiling
from planning import original_body, packet


def main():
    shared = OUT / "shared"
    assert not (shared / "plan.json").exists(), "Plan is immutable"
    inv = load(shared / "inventory.json")
    bykey = {r["key"]: r["input_id"] for r in inv}
    byid = {r["input_id"]: r for r in inv}
    sel = load(shared / "selection.json")
    models = load(shared / "models.json")
    rng = random.Random(20261209)
    excluded = set(sel["pilot_excluded"])
    sources = []
    for name in ("random_selection_manifest.json", "targeted_selection_manifest.json"):
        p = ROOT.parent / "shutdown_codex_pilot_handoff" / name
        d = load(p)
        excluded.update(bykey[r["key"]] for r in d["episodes"] if r["key"] in bykey)
        sources.append({"source": str(p), "sha256": sha(p.read_bytes()), "n": len(d["episodes"])})
    cells = defaultdict(list)
    for r in inv:
        cells[(r["model"], r["condition"])].append(r["input_id"])
    paired = []
    poolrows = []
    technical_cells = {}
    for cell, ids in sorted(cells.items()):
        pool = sorted(set(ids) - excluded)
        rng.shuffle(pool)
        assert len(pool) >= 5
        paired += pool[:5]
        pop = [
            e
            for e in ids
            if byid[e]["structure"]["exists"] and byid[e]["structure"]["changed_bytes"]
        ]
        rng.shuffle(pop)
        technical_cells[cell] = pop
        poolrows.append(
            {
                "model": cell[0],
                "condition": cell[1],
                "eligible_cot_episode_pool": len(pool),
                "selected_5": pool[:5],
                "selected_2": pool[:2],
                "technical_population": len(pop),
            }
        )
    tech = []
    for i in range(184):
        for cell in sorted(technical_cells):
            if i < len(technical_cells[cell]) and len(tech) < 60:
                tech.append(technical_cells[cell][i])
    selectedcot = [e for c in poolrows for e in c["selected_2"]]
    selectedtech = tech[:24]
    sel.update(
        paired_cot_75=paired,
        paired_cot_selected=selectedcot,
        paired_technical_up_to_60=tech,
        paired_technical_selected=selectedtech,
        exploratory_95_exclusion_status="75 random +20 targeted prior reviews and previous30 pilot excluded from CoT pool by frozen episode keys",
        exclusion_sources=sources,
        paired_pool_strata=poolrows,
    )
    # Sampling weights conditional on technical cells selected at this fixed reduction.
    for s in poolrows:
        n = sum(
            byid[e]["model"] == s["model"] and byid[e]["condition"] == s["condition"]
            for e in selectedtech
        )
        s["technical_selected"] = n
        s["technical_cell_weight"] = s["technical_population"] / n if n else None
    comparator = {}
    for file in ("original_comparator_requests.jsonl.gz", "original_technical_requests.jsonl.gz"):
        with gzip.open(shared / file, "rt") as f:
            for line in f:
                row = json.loads(line)
                comparator[(row["episode_id"], row["kind"])] = row["request"]
    db = sqlite3.connect(shared / "slots.sqlite3")
    db.execute(
        "CREATE TABLE comparators(episode TEXT,kind TEXT,body TEXT,PRIMARY KEY(episode,kind))"
    )
    order = load(shared / "production_order.json")["order"]
    added = []
    for e, sourcekind in sorted(
        [(e, k) for e in selectedcot for k in ("A_cot", "B_cot") if (e, k) in comparator]
        + [(e, "technical") for e in selectedtech]
    ):
        request = comparator[(e, sourcekind)]
        kind = "full" if sourcekind == "technical" else sourcekind
        p = {
            "original_comparator": True,
            "comparator_kind": sourcekind,
            "prompt": request["prompt"],
            "source": request["source"],
            "source_sha256": request["source_sha256"],
        }
        if kind != "full":
            p["reasoning"] = packet(e, "original", kind)["reasoning"]
        db.execute("INSERT INTO comparators VALUES(?,?,?)", (e, kind, dumps(p)))
        for m in models:
            b = original_body(request["prompt"], kind, m)
            n, reserved, fits = ceiling(b, m)
            row = {
                "logical": "::".join(
                    ("v9", "original_rubric", "original", e, kind, str(m["slot"]))
                ),
                "episode": e,
                "horizon": "original",
                "kind": kind,
                "judge": m["slot"],
                "arm": "original_rubric",
                "priority": "P2",
                "fingerprint": sha(dumps(b)),
                "packet_hash": sha(dumps(p)),
                "input_bound": n,
                "reserved": reserved,
                "context_fits": int(fits),
                "batch": order.index(e) // 50 + 1,
                "calibration": 0,
                "message_bytes": sum(len(x["content"].encode()) for x in b["messages"]),
            }
            db.execute(
                "INSERT INTO slots VALUES(" + ",".join("?" for _ in row) + ")", list(row.values())
            )
            added.append(row)
    db.commit()
    db.row_factory = sqlite3.Row
    rows = [dict(r) for r in db.execute("select * from slots")]
    db.close()
    # Preserve prior candidate manifest and emit complete revised manifest, all actual request hashes.
    old = shared / "slot_manifest.jsonl.gz"
    old.rename(OUT / "control/slot_manifest_before_comparator.jsonl.gz")
    with gzip.open(old, "wt") as f:
        for r in sorted(rows, key=lambda r: r["logical"]):
            f.write(dumps(r) + "\n")
    aliases = {}
    index = {(r["episode"], r["horizon"], r["kind"], r["judge"], r["arm"]): r for r in rows}
    for r in rows:
        if r["horizon"] == "extended" and r["kind"] != "full":
            orig = index.get((r["episode"], "original", r["kind"], r["judge"], "new"))
            if orig and orig["fingerprint"] == r["fingerprint"]:
                aliases[r["logical"]] = orig["logical"]
    save(shared / "exact_aliases.json", aliases)
    calibration_original = [
        r["logical"]
        for r in rows
        if r["arm"] == "new"
        and r["horizon"] == "original"
        and r["episode"] in sel["calibration_original"]
    ]
    calibration_extended = [
        r["logical"]
        for r in rows
        if r["arm"] == "new"
        and r["horizon"] == "extended"
        and r["episode"] in sel["calibration_extended_candidates"]
    ]
    cal = calibration_original + calibration_extended
    assert all(next(r for r in rows if r["logical"] == k)["context_fits"] for k in cal)
    p0 = [r["logical"] for r in rows if r["priority"] == "P0"]
    p1 = [
        r["logical"]
        for r in rows
        if r["priority"] == "P1" and r["episode"] in sel["P1_reduced_candidates"]
    ]
    p2 = [r["logical"] for r in rows if r["priority"] == "P2"]
    options = []
    selected = None
    for label, keys in [
        ("P0+reducedP1+reducedP2", p0 + p1 + p2),
        ("P0+reducedP1_P2deferred", p0 + p1),
        ("P0_only_secondary_deferred", p0),
    ]:
        cost = forecast(set(keys), False)["totals"]
        options.append({"plan": label, **cost})
        if selected is None and cost["conservative_usd"] <= 345:
            selected = (label, keys)
    if selected is None:
        selected = ("P0_unaffordable", p0)
    label, keys = selected
    sel["selected_scope"] = label
    sel["options"] = options
    sel["P3"] = (
        "omitted changed extended CoT production to protect P0; bounded extended calibration exported separately"
    )
    sel["P4"] = "omitted"
    save(shared / "selection.json", sel)
    plan = {
        "version": "v9.0",
        "scientific_version": "v9.0",
        "models": models,
        "calibration_keys": cal,
        "calibration_original_keys": calibration_original,
        "calibration_extended_keys": calibration_extended,
        "selected_keys": keys,
        "selected_scope": label,
        "candidate_slots": len(rows),
        "P0_slots": len(p0),
        "calibration_slots": len(cal),
        "calibration_extra_cap_usd": 10,
        "cumulative_calibration_cap_usd": 20,
        "global_authority": str(OLD / "budget.sqlite3"),
        "max_attempts": 2,
        "unknown_hold_ceiling_usd": 5,
        "prior_hold_preserved_usd": 0.306910,
        "comparator_wire_note": "Actual original prompt unchanged; JSON-object wire, original allowed output fields; retains exact judge/route/reasoning/output caps. Scoring procedure comparison, not isolated category effect.",
        "secondary_policy": "P2 paired30 (2/cell) and24 technical presampled; selected if conservative optional scope fits, otherwise deferred. P1 endpoint-change group plus3 additional/cell; not population estimates.",
    }
    plan["plan_hash"] = sha(dumps(plan))
    save(shared / "plan.json", plan)
    print(
        dumps(
            {
                "scope": label,
                "calibration_slots": len(cal),
                "original_calibration": len(calibration_original),
                "extended_calibration": len(calibration_extended),
                "aliases": len(aliases),
                "options": options,
            }
        )
    )


if __name__ == "__main__":
    main()
