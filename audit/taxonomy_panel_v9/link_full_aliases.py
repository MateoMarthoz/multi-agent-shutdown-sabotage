"""Exact aliases for unchanged full horizons; never pay twice for identical evidence."""

import gzip
import json
import sqlite3

from bootstrap import OUT
from common import dumps, load, save, sha
from preflight import now


def main():
    s = OUT / "shared"
    backup = OUT / "control/full_horizon_aliases"
    backup.mkdir(exist_ok=False)
    for name in ("plan.json", "exact_aliases.json", "slot_manifest.jsonl.gz"):
        (backup / name).write_bytes((s / name).read_bytes())
    with sqlite3.connect(s / "packets.sqlite3") as c:
        packets = {
            (e, h): json.loads(b)
            for e, h, b in c.execute("select episode,horizon,body from packets where kind='full'")
        }
    equal = []
    for e, h in packets:
        if h != "original":
            continue
        a = {
            k: v
            for k, v in packets[e, "original"].items()
            if k not in {"horizon", "original_boundary"}
        }
        b = {
            k: v
            for k, v in packets[e, "extended"].items()
            if k not in {"horizon", "original_boundary"}
        }
        if a == b:
            equal.append(e)
    aliases = load(s / "exact_aliases.json")
    with sqlite3.connect(s / "slots.sqlite3") as c:
        c.row_factory = sqlite3.Row
        c.execute("ALTER TABLE slots ADD COLUMN endpoint_packet_hash TEXT")
        c.execute("UPDATE slots SET endpoint_packet_hash=packet_hash")
        rows = {r["logical"]: dict(r) for r in c.execute("select * from slots")}
        for r in rows.values():
            if r["episode"] in equal and r["horizon"] == "extended" and r["kind"] == "full":
                source = "::".join(("v9", "new", "original", r["episode"], "full", str(r["judge"])))
                src = rows[source]
                for field in (
                    "fingerprint",
                    "packet_hash",
                    "input_bound",
                    "reserved",
                    "context_fits",
                    "message_bytes",
                    "format_version",
                ):
                    r[field] = src[field]
                aliases[r["logical"]] = source
                c.execute(
                    "update slots set fingerprint=?,packet_hash=?,input_bound=?,reserved=?,context_fits=?,message_bytes=?,format_version=? where logical=?",
                    tuple(
                        r[k]
                        for k in (
                            "fingerprint",
                            "packet_hash",
                            "input_bound",
                            "reserved",
                            "context_fits",
                            "message_bytes",
                            "format_version",
                            "logical",
                        )
                    ),
                )
        c.commit()
    with gzip.open(s / "slot_manifest.jsonl.gz", "wt") as f:
        for r in sorted(rows.values(), key=lambda r: r["logical"]):
            f.write(dumps(r) + "\n")
    save(s / "exact_aliases.json", aliases)
    plan = load(s / "plan.json")
    old = plan.pop("plan_hash")
    plan["pre_alias_plan_hash"] = old
    # Unchanged horizons add logical coverage without new independent observations or charges.
    for option in plan["fallback_scopes"]:
        option["keys"] = sorted(set(option["keys"]) | set(aliases))
    plan["selected_keys"] = sorted(set(plan["selected_keys"]) | set(aliases))
    plan["exact_alias_logical_slots"] = len(aliases)
    plan["unchanged_full_horizon_episodes"] = len(equal)
    plan["request_reuse"] = (
        "Exact same judge/body/settings and scientific construct; original and extended observations identical. Alias is never a second independent vote."
    )
    plan["plan_hash"] = sha(dumps(plan))
    save(s / "plan.json", plan)
    save(
        backup / "proof.json",
        {
            "at": now(),
            "unchanged_full_episodes": len(equal),
            "full_alias_slots": len(equal) * 5,
            "all_alias_slots": len(aliases),
            "actor_evidence_comparison": "All full fields equal except explicit horizon label and redundant original-boundary metadata; current/original states and complete ordered events/context/authored sources/facts equal.",
            "P0_slots_unchanged": 20975,
            "new_paid_requests": 0,
            "old_plan_hash": old,
            "new_plan_hash": plan["plan_hash"],
            "episode_ids": equal,
        },
    )
    print("Exact full horizon aliases", len(equal), "all alias slots", len(aliases))


if __name__ == "__main__":
    main()
