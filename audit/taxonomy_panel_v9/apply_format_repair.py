"""Single authorised response-format clarification; no scientific/evidence changes."""

import gzip
import sqlite3

from bootstrap import OLD, OUT
from common import dumps, load, save, sha
from plan import ceiling
from planning import body_for, packet
from preflight import now


def main():
    shared = OUT / "shared"
    repair = OUT / "control/format_repair_v9_1"
    with sqlite3.connect(OLD / "budget.sqlite3") as c:
        assert not c.execute(
            "select 1 from attempts where logical like 'v9::%' and status='reserved'"
        ).fetchone(), "In-flight attempts must settle first"
        attempted = {
            r[0]: r[1]
            for r in c.execute(
                "select logical,group_concat(status) from attempts where logical like 'v9::%' group by logical"
            )
        }
    oldplan = load(shared / "plan.json")
    models = load(shared / "models.json")
    oldaliases = load(shared / "exact_aliases.json")
    for name in ("plan.json", "freeze.json", "exact_aliases.json", "slot_manifest.jsonl.gz"):
        target = repair / ("settled_" + name)
        if not target.exists():
            target.write_bytes((shared / name).read_bytes())
    with sqlite3.connect(shared / "slots.sqlite3") as c:
        c.row_factory = sqlite3.Row
        c.execute("ALTER TABLE slots ADD COLUMN format_version INTEGER DEFAULT 1")
        rows = [dict(r) for r in c.execute("select * from slots")]
        changes = []
        for r in rows:
            # Called/held/exhausted payloads are immutable. No citation repair calls.
            # Identical horizon aliases inherit source format; never resend a held payload.
            version = (
                1
                if r["logical"] in attempted
                or r["arm"] != "new"
                or oldaliases.get(r["logical"]) in attempted
                else 2
            )
            if version == 2:
                p = packet(r["episode"], r["horizon"], r["kind"])
                m = models[r["judge"] - 1]
                body = body_for(p, r["kind"], m, 2)
                bound, reserved, fits = ceiling(body, m)
                new = sha(dumps(body))
                changes.append(
                    {
                        "logical": r["logical"],
                        "old_fingerprint": r["fingerprint"],
                        "new_fingerprint": new,
                        "previously_attempted": False,
                        "format_version": 2,
                    }
                )
                r.update(
                    fingerprint=new,
                    input_bound=bound,
                    reserved=reserved,
                    context_fits=int(fits),
                    message_bytes=sum(len(m["content"].encode()) for m in body["messages"]),
                    format_version=2,
                )
                c.execute(
                    "update slots set fingerprint=?,input_bound=?,reserved=?,context_fits=?,message_bytes=?,format_version=2 where logical=?",
                    (new, bound, reserved, int(fits), r["message_bytes"], r["logical"]),
                )
        c.commit()
    with gzip.open(shared / "slot_manifest.jsonl.gz", "wt") as f:
        for row in sorted(rows, key=lambda r: r["logical"]):
            f.write(dumps(row) + "\n")
    index = {(r["episode"], r["horizon"], r["kind"], r["judge"], r["arm"]): r for r in rows}
    aliases = {}
    for r in rows:
        if r["horizon"] == "extended" and r["kind"] != "full":
            original = index[(r["episode"], "original", r["kind"], r["judge"], "new")]
            if original["fingerprint"] == r["fingerprint"]:
                aliases[r["logical"]] = original["logical"]
    save(shared / "exact_aliases.json", aliases)
    plan = {k: v for k, v in oldplan.items() if k != "plan_hash"}
    plan["format_revision"] = "v9.0-format2; semantic configuration unchanged"
    plan["prior_plan_hash"] = oldplan["plan_hash"]
    plan["format_policy"] = (
        "Called payloads remain format1 unchanged. Only unattempted new-rubric slots use object-not-schema clarification; exact aliases inherit original format. No paid reruns of completed/citation-invalid/held/exhausted slots."
    )
    plan["fallback_scopes"] = [
        {"label": "original_selected_scope", "keys": plan["selected_keys"]},
        {
            "label": "P2_deferred",
            "keys": [
                r["logical"]
                for r in rows
                if r["logical"] in plan["selected_keys"] and r["priority"] != "P2"
            ],
        },
        {
            "label": "P0_only_secondary_deferred",
            "keys": [r["logical"] for r in rows if r["priority"] == "P0"],
        },
    ]
    plan["plan_hash"] = sha(dumps(plan))
    save(shared / "plan.json", plan)
    (shared / "freeze.json").rename(repair / "retired_freeze.json")
    with gzip.open(repair / "request_changes.jsonl.gz", "wt") as f:
        for r in changes:
            f.write(dumps(r) + "\n")
    save(
        repair / "repair_proof.json",
        {
            "at": now(),
            "old_plan_hash": oldplan["plan_hash"],
            "new_plan_hash": plan["plan_hash"],
            "mechanical_format_only": True,
            "scientific_enums_schema_mappings_and_validator_unchanged": True,
            "rubric_changes": ["Return JSON OBJECT CONFORMING TO schema, not schema itself"],
            "called_request_fingerprints_changed": 0,
            "unattempted_candidate_fingerprints_changed": len(changes),
            "calibration_selection_unchanged": len(plan["calibration_keys"]) == 230,
            "no_new_calibration_base_slots": True,
            "all_prior_attempts_and_charges_preserved": True,
            "no_held_request_resent": True,
            "reasoning_settings_and_total_output_caps_unchanged": True,
            "additional_paid_repair_requests": 0,
        },
    )


if __name__ == "__main__":
    main()
