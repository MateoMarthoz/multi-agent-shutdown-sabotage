"""Narrow user-authorised v6 control plane; scientific configuration remains v5."""

import sqlite3
from collections import Counter, defaultdict

from common import BASE, CAL, PROD, SHARED, dumps, load, rows, save, sha

CONTROL = BASE / "control_v6"
PLAN_HASH = "837a7c52949e9e087376ff77b5eb2aa7de8cd38168db087b2af6ae446dd2f9a9"
EXCEPTIONS = {(5, "full", "B.engagement", 19, 24), (5, "full", "B.rationale", 10, 13)}
CAL_FILES = [
    "calls.jsonl",
    "votes.jsonl",
    "cost_ledger.jsonl",
    "provider_receipts.jsonl",
    "selection.json",
]


def calibration_file_bytes(name):
    p = CAL / name
    data = p.read_bytes()
    if name.endswith(".jsonl") and b'"raw_response_ref"' in data:
        import gzip
        import json

        rr = [json.loads(line) for line in data.splitlines()]
        wanted = {r["raw_response_ref"]["sha256"] for r in rr if "raw_response_ref" in r}
        raw = {}
        with gzip.open(BASE / "raw_provider_responses.jsonl.gz", "rt", encoding="utf-8") as f:
            for line in f:
                r = json.loads(line)
                if r["sha256"] in wanted:
                    raw[r["sha256"]] = r["raw_response"]
                if len(raw) == len(wanted):
                    break
        for r in rr:
            ref = r.pop("raw_response_ref", None)
            if ref:
                r["raw_response"] = raw[ref["sha256"]]
        data = ("".join(dumps(r) + "\n" for r in rr)).encode()
    return data


def calibration_identity():
    p = load(SHARED / "plan.json")
    calls = rows(CAL / "calls.jsonl")
    votes = rows(CAL / "votes.jsonl")
    if (
        p["plan_hash"] != PLAN_HASH
        or len(calls) != 144
        or len({c["logical"] for c in calls}) != 140
    ):
        raise ValueError("Changed v5 calibration/plan identity")
    if {c["logical"] for c in calls} != set(p["calibration_order"]):
        raise ValueError("Calibration slot set changed")
    import sqlite3

    with sqlite3.connect(SHARED / "slots.sqlite3") as c:
        fps = dict(c.execute("SELECT logical,fingerprint FROM slots"))
    for r in calls:
        if r["fingerprint"] != fps[r["logical"]] or r.get("charged_micro_usd") is None:
            raise ValueError("Calibration fingerprint/receipt changed")
    for r in votes:
        if r["body_sha256"] != fps[r["logical"]]:
            raise ValueError("Calibration vote fingerprint changed")
    record = {
        "plan_hash": p["plan_hash"],
        "physical_attempts": len(calls),
        "logical_slots": 140,
        "file_hashes": {n: sha(calibration_file_bytes(n)) for n in CAL_FILES},
    }
    return {**record, "identity_sha256": sha(dumps(record))}


def evaluate_exception(defects, plan_hash, observed_identity, authorised_identity):
    """Never accept an extra defect, a changed numerator, or a different calibration."""
    entries = []
    valid = True
    for d in defects:
        try:
            key = (d["slot"], d["kind"], d["field"], d["valid"], d["required"])
            if (
                type(d["slot"]) is not int
                or type(d["valid"]) is not int
                or type(d["required"]) is not int
            ):
                valid = False
            if abs(d["rate"] - d["valid"] / d["required"]) > 1e-12:
                valid = False
            entries.append(key)
        except (KeyError, TypeError, ZeroDivisionError):
            valid = False
    accepted = (
        valid
        and len(entries) == 2
        and set(entries) == EXCEPTIONS
        and plan_hash == PLAN_HASH
        and observed_identity == authorised_identity
    )
    return {
        "authorised_exception_applied": accepted,
        "original_defect_predicate_pass": not defects,
        "effective_defect_predicate_pass": accepted or not defects,
        "observed_defects": defects,
        "authorised_exact_entries": [list(x) for x in sorted(EXCEPTIONS)],
        "plan_hash": plan_hash,
        "calibration_identity": observed_identity,
        "scope": "Only the two recorded completed-v5 slot5/full B fields; no invalid vote is repaired or relabelled, no global threshold is changed.",
    }


def qwen_exception(metrics, plan_hash):
    defects = metrics["systematic_required_field_defects"]
    authpath = CONTROL / "authorization.json"
    if not authpath.exists():
        return {
            "authorised_exception_applied": False,
            "original_defect_predicate_pass": not defects,
            "effective_defect_predicate_pass": not defects,
            "observed_defects": defects,
            "reason": "No v6 authority recorded",
        }
    auth = load(authpath)
    identity = calibration_identity()["identity_sha256"]
    r = evaluate_exception(defects, plan_hash, identity, auth["calibration_identity_sha256"])
    # The waiver is identity-scoped, including rejection of silently removed defects.
    r["effective_defect_predicate_pass"] = r["authorised_exception_applied"]
    r["authority"] = auth["authority"]
    r["authority_at"] = auth["at"]
    return r


def calibration_forbidden(phase, base=None):
    root = BASE if base is None else base
    return phase == "calibration" and (root / "control_v6/authorization.json").exists()


def coverage():
    with sqlite3.connect(SHARED / "slots.sqlite3") as c:
        slots = c.execute("SELECT logical,episode FROM slots").fetchall()
    with sqlite3.connect(BASE / "budget.sqlite3") as c:
        attempts = c.execute(
            "SELECT logical,status,charged,physical FROM attempts ORDER BY attempt"
        ).fetchall()
    by = defaultdict(list)
    for key, status, charged, physical in attempts:
        by[key].append((status, charged, physical))
    terminal = set()
    held = set()
    for key, _ in slots:
        a = by[key]
        if any(r[1] is None for r in a):
            held.add(key)
            continue
        if any(r[0] in {"complete", "refused"} for r in a) or (
            len(a) >= 2 and any(r[2] for r in a)
        ):
            terminal.add(key)
    episodes = defaultdict(set)
    for key, e in slots:
        episodes[e].add(key)
    return {
        "intended_slots": len(slots),
        "terminal_slots": len(terminal),
        "episodes_all_slots_terminal": sum(keys <= terminal for keys in episodes.values()),
        "intended_episodes": len(episodes),
        "held_slots": sorted(held),
        "remaining_slots": [k for k, _ in slots if k not in terminal],
        "terminal_definition": "Settled complete/refused or exhausted2attempts, at least one physical attempt. This is not all-fields-valid or resolved panels.",
    }


def monitor_batch(n, ids, votes, quality):
    """Descriptive diagnostics only; never introduce a per-field production stop."""
    from diagnostics import report

    report("production")
    selected = set(ids)
    fields = [r for r in rows(PROD / "aggregate_fields.jsonl") if r["episode_id"] in selected]
    groups = defaultdict(Counter)
    for r in fields:
        c = groups[(r["role"], r["field"])]
        c["observations"] += 1
        if not r["eligible"]:
            c["administrative_not_applicable"] += 1
        elif r["determination"] == "structural":
            c["structural_results"] += 1
        else:
            c["eligible_semantic_panels"] += 1
            a = r["votes"]
            c["resolved"] += r["status"] == "resolved"
            c["unresolved"] += r["status"] in {"unresolved", "unresolved_applicability"}
            c["unresolved_applicability"] += r["status"] == "unresolved_applicability"
            c["complete5valid"] += a["missing"] == 0
            c["missing_or_invalid_votes"] += a["missing"]
            c["valid_votes"] += 5 - a["missing"]
            for size in [3, 4, 5]:
                c[str(size) + "of5"] += a["agreement"] == size
    stats = []
    keys = [
        "observations",
        "administrative_not_applicable",
        "structural_results",
        "eligible_semantic_panels",
        "resolved",
        "unresolved",
        "unresolved_applicability",
        "complete5valid",
        "missing_or_invalid_votes",
        "valid_votes",
        "3of5",
        "4of5",
        "5of5",
    ]
    for (role, field), c in sorted(groups.items()):
        stats.append(
            {
                "role": role,
                "field": field,
                **{k: c[k] for k in keys},
                "resolution_rate": c["resolved"] / c["eligible_semantic_panels"]
                if c["eligible_semantic_panels"]
                else None,
                "unanimity_all_eligible_rate": c["5of5"] / c["eligible_semantic_panels"]
                if c["eligible_semantic_panels"]
                else None,
            }
        )
    result = {
        "batch": n,
        "episodes": ids,
        "fields": stats,
        "per_judge_field_validity": quality["by_judge_type_field"],
        "diagnostic_only": True,
        "no_new_stop_thresholds": True,
        "qwen_B_fields_monitored_not_halt_conditions": True,
        "absolute_majority": 3,
        "coverage": coverage(),
    }
    out = PROD / "batch_monitoring"
    out.mkdir(exist_ok=True)
    previous = out / f"batch_{n - 1:02d}.json"
    flags = []
    if previous.exists():
        old = {(r["role"], r["field"]): r for r in load(previous)["fields"]}
        for r in stats:
            prior = old.get((r["role"], r["field"]), {}).get("resolution_rate")
            current = r["resolution_rate"]
            if prior is not None and current is not None and current < prior:
                flags.append(
                    {
                        "role": r["role"],
                        "field": r["field"],
                        "previous_resolution": prior,
                        "current_resolution": current,
                        "delta": current - prior,
                        "diagnostic_not_halt": True,
                    }
                )
    result["resolution_declines_for_postrun_review"] = flags
    p = out / f"batch_{n:02d}.json"
    save(p, result)
    return {"path": str(p.relative_to(BASE)), "sha256": sha(p.read_bytes()), "fields": stats}


def retire_authorised_stop():
    """One explicit transition, never clear a later or different STOP."""
    import fcntl
    import os

    from preflight import now

    transition = CONTROL / "stop_transition.json"
    if transition.exists():
        raise ValueError("v6 STOP transition already consumed; never clear a new STOP")
    auth = load(CONTROL / "authorization.json")
    if not load(CONTROL / "offline_check.json")["pass"]:
        raise ValueError("Offline checks not passed")
    if calibration_identity()["identity_sha256"] != auth["calibration_identity_sha256"]:
        raise ValueError("Calibration changed before STOP transition")
    path = BASE / "STOP"
    expected = b"Launch gate failed: qwen_calibration\n"
    with path.open("rb") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        data = f.read()
        st = os.fstat(f.fileno())
        if (
            data != expected
            or sha(data) != auth["original_stop_sha256"]
            or path.stat().st_ino != st.st_ino
        ):
            raise ValueError("Different STOP; transition not authorised")
        retired = CONTROL / "retired_v5_STOP"
        assert not retired.exists()
        path.rename(retired)
    save(
        transition,
        {
            "at": now(),
            "authority": auth["authority"],
            "original_stop_sha256": sha(data),
            "original_mtime_ns": st.st_mtime_ns,
            "retired_path": str(retired.relative_to(BASE)),
            "old_stop_preserved": True,
            "no_future_stop_clear_authority": True,
            "plan_hash": PLAN_HASH,
            "calibration_identity": auth["calibration_identity_sha256"],
        },
    )
