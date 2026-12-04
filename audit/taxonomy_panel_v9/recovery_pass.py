"""One authorised settled-API recovery pass, alongside the untouched controller.

No frozen file is modified or reloaded. The existing transport is reused with
only its two-attempt admission bound extended to three for a frozen allowlist.
The cumulative transactional budget already enforces the three-attempt maximum.
"""

import argparse
import ast
import inspect
import json
import os
import sqlite3
import time
from pathlib import Path

import transport
from accounting import AUTHORITY, CumulativeBudget, completion_gate
from auth_control import now
from bootstrap import OUT
from budget import micro_ceil
from common import load, save, sha
from lease import controller_lease
from planning import body_for_slot, slot

DEST = OUT / "control/settled_api_recovery"


def eligible(rows, attempts):
    """No parsed judgments, refusals, unreceipted attempts or ambiguous resends."""
    if not rows or not attempts or len(attempts) >= 3:
        return False
    if any(a["charged"] is None or a["status"] != "failed" for a in attempts):
        return False
    if any(r.get("parseable") or r.get("valid_fields", 0) for r in rows):
        return False
    last = max(rows, key=lambda r: r["attempt"])
    if last.get("judge", last.get("slot")) not in {1, 2, 3, 5}:
        return False
    if not last.get("retryable") or last.get("status") != "failed":
        return False
    return bool(
        last.get("parse_error")
        or last.get("upstream_fault")
        or last.get("http_status", 200) in {408, 429, 500, 502, 503, 504}
        or last.get("finish_reason") == "length"
    )


def receipt_settled(call, attempt):
    if call.get("fingerprint") != attempt["fingerprint"]:
        return False
    try:
        raw = json.loads(call["raw_response"])
    except (KeyError, TypeError, ValueError):
        return False
    cost = raw.get("usage", {}).get("cost")
    if isinstance(cost, (float, int)) and cost >= 0:
        return micro_ceil(cost) == attempt["charged"]
    return bool(
        attempt["charged"] == 0
        and 400 <= call.get("http_status", 0) < 500
        and call.get("zero_charge_basis")
    )


def scoped_attempt(allow_complete=False):
    source = inspect.getsource(transport.run_attempt)
    tree = ast.parse(source)
    replacements = 0
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Compare)
            and ast.dump(node.left) == ast.dump(ast.parse("len(prior)", mode="eval").body)
            and len(node.ops) == 1
            and isinstance(node.ops[0], ast.GtE)
            and len(node.comparators) == 1
            and isinstance(node.comparators[0], ast.Constant)
            and node.comparators[0].value == 2
        ):
            node.comparators[0].value = 3
            replacements += 1
    if replacements != 1:
        raise ValueError("Frozen transport admission guard differs; no dispatch")
    if allow_complete:
        replace_complete_guard(tree)
    namespace = dict(transport.__dict__)
    exec(compile(tree, "<authorised-single-recovery-admission>", "exec"), namespace)
    return namespace["run_attempt"], source, ast.unparse(tree)


def replace_complete_guard(tree):
    """Allow only manifest-authorised schema-invalid complete responses, never refusals."""
    found = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Set) and {getattr(x, "value", None) for x in node.elts} == {
            "complete",
            "refused",
        }:
            node.elts = [x for x in node.elts if x.value != "complete"]
            found += 1
    if found != 1:
        raise ValueError("Unexpected terminal guard; no recovery dispatch")


def prepare():
    DEST.mkdir(parents=True, exist_ok=True)
    if (DEST / "manifest.json").exists():
        return load(DEST / "manifest.json")
    transport.frozen()
    records = {}
    for phase in ("calibration", "production"):
        with (OUT / phase / "calls.jsonl").open() as f:
            for line in f:
                r = json.loads(line)
                records[(r["logical"], r["attempt"])] = r
    with sqlite3.connect(f"file:{AUTHORITY}?mode=ro", uri=True) as c:
        c.row_factory = sqlite3.Row
        groups = {}
        for a in c.execute("SELECT * FROM attempts WHERE logical LIKE 'v9::new::original::%'"):
            groups.setdefault(a["logical"], []).append(dict(a))
    selected = []
    for key, attempts in sorted(groups.items()):
        rows = [records.get((key, a["attempt"]), {}) for a in attempts]
        if any(not r for r in rows) or not eligible(rows, attempts):
            continue
        if not all(receipt_settled(r, a) for r, a in zip(rows, attempts, strict=True)):
            continue
        r = slot(key)
        body, _ = body_for_slot(r)
        if sha(transport.dumps(body).encode()) != r["fingerprint"]:
            raise ValueError("Exact request fingerprint mismatch")
        selected.append(
            {
                "logical": key,
                "baseline_attempts": len(attempts),
                "fingerprint": r["fingerprint"],
                "reserved": r["reserved"],
                "judge": r["judge"],
            }
        )
    _, source, adapted = scoped_attempt()
    (DEST / "original_run_attempt_source.txt").write_text(source)
    (DEST / "authorised_run_attempt_source.txt").write_text(adapted)
    result = {
        "at": now(),
        "authority": "User authorised one additional settled API recovery attempt per eligible slot; no Mistral, evidence failures, disagreements or ambiguous charges.",
        "plan_sha256": sha((OUT / "shared/plan.json").read_bytes()),
        "transport_sha256": sha(Path(transport.__file__).read_bytes()),
        "slots": selected,
        "worst_case_additional_micro_usd": sum(r["reserved"] for r in selected),
        "all_attempts_preserved": True,
        "workers": 1,
    }
    save(DEST / "manifest.json", result)
    return result


def execute(parent_pid):
    from control_workflow import routes
    from runtime_ops import CUTOFF

    manifest = load(DEST / "manifest.json")
    budget = CumulativeBudget(AUTHORITY)
    plan = transport.frozen()
    if sha((OUT / "shared/plan.json").read_bytes()) != manifest["plan_sha256"]:
        raise ValueError("Plan changed")
    if sha(Path(transport.__file__).read_bytes()) != manifest["transport_sha256"]:
        raise ValueError("Transport changed")
    fresh = routes()
    save(DEST / "fresh_routes.json", fresh)
    rolling = max((OUT / "production").glob("rolling_*.json"), key=lambda p: p.stat().st_mtime)
    forecast = load(rolling)["forecast"]
    maximum = manifest["worst_case_additional_micro_usd"] / 1e6
    gate = completion_gate(
        forecast["conservative_usd"] + maximum,
        forecast["expected_usd"] + maximum,
        budget.summary(),
        fresh["live_allowance"]["remaining_usd"],
    )
    save(DEST / "fresh_budget_gate.json", gate)
    if not fresh["pass"] or not gate["pass"] or transport.STOP.exists():
        raise ValueError("Recovery operational/budget gate failed")
    attempt, _, _ = scoped_attempt()
    with controller_lease(DEST / "recovery.lock"):
        for entry in manifest["slots"]:
            if time.time() >= CUTOFF - 600 or transport.STOP.exists():
                break
            os.kill(parent_pid, 0)
            state = budget.state(entry["logical"])
            # Crash/resume cannot create a second recovery attempt, including unknown charges.
            if len(state) != entry["baseline_attempts"] or any(s[2] is None for s in state):
                continue
            while budget.summary()["active_reserved"] + entry["reserved"] > 4_000_000:
                if time.time() >= CUTOFF - 600 or transport.STOP.exists():
                    return
                os.kill(parent_pid, 0)
                time.sleep(5)
            result = attempt(slot(entry["logical"]), "production", budget, plan)
            transport.append(
                DEST / "results.jsonl",
                {
                    "at": now(),
                    **entry,
                    "new_attempt": result.get("attempt"),
                    "status": result.get("status"),
                    "charged_micro_usd": result.get("charged_micro_usd"),
                    "valid_fields": result.get("valid_fields", 0),
                    "parseable": result.get("parseable", False),
                    "no_further_retry": True,
                },
            )
        save(DEST / "finished.json", {"at": now(), "no_additional_retries": True})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--parent-pid", type=int)
    args = parser.parse_args()
    if args.prepare:
        print(json.dumps(prepare()))
    elif args.execute and args.parent_pid:
        execute(args.parent_pid)
    else:
        parser.error("Explicit --prepare or --execute --parent-pid required")
