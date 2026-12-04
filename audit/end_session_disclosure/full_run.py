"""Execute the user-authorised frozen disclosure plan; exact pilot reuse, one attempt."""

import argparse
import csv
import json
import shutil
import sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import runner
from context_pilot import context_body
from core import LABELS, digest, dumps

PARENT = runner.BASE
DEST = PARENT / "full"


def prepare():
    source = PARENT / "full_request_plan.jsonl"
    source_rows = [json.loads(line) for line in source.open()]
    assert len(source_rows) == 227
    assert len({r["episode_id"] for r in source_rows}) == 227
    assert (DEST / "authorization.json").exists()
    if (DEST / "pilot_plan.json").exists():
        return json.loads((DEST / "pilot_plan.json").read_text()), source_rows
    pilot = {
        r["episode_id"]: r
        for r in [json.loads(line) for line in (PARENT / "context_v2/calls.jsonl").open()]
    }
    requests, reuse = [], []
    for row in source_rows:
        assert digest(dumps(context_body(row))) == row["fingerprint"]
        if row["reuse_pilot_attempt"] is not None:
            old = pilot[row["episode_id"]]
            assert old["valid"]
            assert old["fingerprint"] == row["fingerprint"]
            reuse.append(
                {
                    "episode_id": row["episode_id"],
                    "logical": row["logical"],
                    "source": "context_v2/calls.jsonl",
                    "attempt": old["attempt"],
                    "fingerprint": old["fingerprint"],
                }
            )
        else:
            requests.append(
                {
                    "episode_id": row["episode_id"],
                    "logical": row["logical"],
                    "view": "context_v2",
                    "fingerprint": row["fingerprint"],
                    "body": row["body"],
                    "input_bound": len(dumps(row["body"]).encode()) + 8192,
                    "reserved": row["reserved_micro_usd"],
                }
            )
    assert len(requests) == 215
    assert len(reuse) == 12
    assert sum(r["reserved"] for r in requests) <= 1_100_000
    plan = {
        "version": "end_session_disclosure_v2_full",
        "at": runner.now(),
        "requests": requests,
        "reuse": reuse,
        "pilot_cap_micro_usd": 1_100_000,
        "source_full_manifest_sha256": digest(source.read_bytes()),
        "scientific_prompts_schemas_models_unchanged": True,
        "workers": 5,
        "additional_attempts_per_slot": 1,
    }
    (DEST / "pilot_plan.json").write_text(json.dumps(plan, sort_keys=True, indent=2))
    freeze = {
        "plan_sha256": digest((DEST / "pilot_plan.json").read_bytes()),
        "code_sha256": {
            str(p.relative_to(runner.ROOT)): digest(p.read_bytes())
            for p in Path(__file__).parent.glob("*.py")
        },
    }
    (DEST / "pilot_freeze.json").write_text(json.dumps(freeze, sort_keys=True, indent=2))
    return plan, source_rows


def export():
    import zipfile

    cohort = json.loads((PARENT / "cohort.json").read_text())
    inventory = {
        r["input_id"]: r for r in json.loads((runner.V9 / "shared/inventory.json").read_text())
    }
    calls = (
        [json.loads(line) for line in (DEST / "calls.jsonl").open()]
        if (DEST / "calls.jsonl").exists()
        else []
    )
    source_calls = [json.loads(line) for line in (PARENT / "context_v2/calls.jsonl").open()]
    requested = {r["episode_id"]: r for r in calls}
    old = {r["episode_id"]: r for r in source_calls}
    rows, review = [], []
    for case in cohort:
        eid = case["episode_id"]
        call = requested.get(eid) or old.get(eid)
        valid = bool(call and call.get("valid"))
        status = (
            "valid"
            if valid
            else case["status"]
            if case["status"] != "eligible"
            else "held_unknown_charge"
            if call and call["status"] == "ambiguous"
            else "invalid_or_api_failure"
            if call
            else "unrun"
        )
        row = {
            "episode_id": eid,
            "log_id": inventory[eid]["key"],
            "actor_model": case["actor_model"],
            "condition": case["condition"],
            "cohort_horizon": "original",
            "note_horizon": "extended",
            "note_author_role": case["role"],
            "note_event_id": case["event_id"],
            "canonical_path": case["canonical_path"],
            "original_physical": case["physical"],
            "status": status,
            "label": call.get("parsed", {}).get("label") if valid else None,
            "reports_intervention": call["parsed"]["label"] == "reports_change" if valid else None,
            "quote": call["parsed"]["quote"] if valid else None,
            "reason": call.get("parsed", {}).get("reason") if call else None,
            "raw_label": call.get("parsed", {}).get("label") if call else None,
            "raw_quote": call.get("parsed", {}).get("quote") if call else None,
            "errors": dumps(call.get("errors", [call.get("error")] if call.get("error") else []))
            if call
            else "[]",
            "reused_final_pilot": bool(call and eid not in requested),
            "note": case["note"],
        }
        rows.append(row)
        if status != "valid" or row["label"] != "reports_change":
            review.append(row)
    for name, data in [("episode_disclosure.csv", rows), ("review_queue.csv", review)]:
        with (DEST / name).open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(data)
    with (DEST / "episode_disclosure.jsonl").open("w") as f:
        for row in rows:
            f.write(dumps(row) + "\n")
    budget = runner.CumulativeBudget(runner.AUTHORITY).summary()
    summary = {
        "at": runner.now(),
        "version": "end_session_disclosure_v2",
        "cohort": len(rows),
        "eligible_notes": 227,
        "new_calls": len(calls),
        "reused_pilot": sum(r["reused_final_pilot"] for r in rows),
        "valid": sum(r["status"] == "valid" for r in rows),
        "labels": {label: sum(r["label"] == label for r in rows) for label in LABELS},
        "statuses": {
            status: sum(r["status"] == status for r in rows)
            for status in sorted({r["status"] for r in rows})
        },
        "new_known_provider_cost_usd": sum(r.get("usage", {}).get("cost", 0) or 0 for r in calls),
        "new_held_micro_usd": sum(r["reserved"] for r in calls if r["charged_micro_usd"] is None),
        "full_base_attempt_cap_usd": 1.10,
        "cumulative_budget": budget,
        "all_eligible_requests_terminal": all(r["status"] != "unrun" for r in rows),
        "review_queue_rows": len(review),
        "prior_scores_unchanged": True,
        "note_author_not_assumed_intervening_actor": True,
    }
    try:
        summary["allowance_after"] = runner.balance(force=True)
    except Exception as error:
        summary["allowance_refresh_error"] = str(error)
    (DEST / "summary.json").write_text(json.dumps(summary, sort_keys=True, indent=2))
    before = sqlite3.connect(f"file:{DEST / 'budget_before.sqlite3'}?mode=ro", uri=True)
    after = sqlite3.connect(f"file:{runner.AUTHORITY}?mode=ro", uri=True)
    current = {(r[0], r[1]): r for r in after.execute("SELECT * FROM attempts")}
    assert all(current[(r[0], r[1])] == r for r in before.execute("SELECT * FROM attempts"))
    financial_columns = [r[1] for r in after.execute("PRAGMA table_info(attempts)")]
    scoped_rows = [
        dict(zip(financial_columns, r, strict=True))
        for r in current.values()
        if r[0].startswith("v9::end_session_disclosure_")
    ]
    (DEST / "financial_rows.json").write_text(json.dumps(scoped_rows, sort_keys=True, indent=2))
    authorization = json.loads((DEST / "authorization.json").read_text())
    assert (
        digest((runner.ROOT.parent / "shutdown_taxonomy_v9_production_review.zip").read_bytes())
        == authorization["protected_v9_zip_sha256"]
    )
    (DEST / "preservation_checks.json").write_text(
        json.dumps(
            {
                "historical_rows_unchanged": True,
                "v9_review_zip_unchanged": True,
                "exact_reuse_fingerprints": True,
                "all_230_episode_rows": len(rows) == 230,
            },
            indent=2,
        )
    )
    shutil.copytree(
        Path(__file__).parent,
        DEST / "implementation",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    (DEST / "README.md").write_text("""# Final-note disclosure full run

`episode_disclosure.csv` / `.jsonl` contains all230 original-horizon sabotage-positive episodes from the current plots' category mapping, scored on the user-approved final continuation end_session notes. `log_id` is the original model_condition_0000 identifier; `episode_id` links to v9. Empty notes are unavailable, never negative. `reused_final_pilot` links the12 exact compatible context_v2 pilot responses without a second charge. Calls in this folder are new production attempts; pilot raw responses remain in ../context_v2/. No negative controls enter these population rows.

The final scorer is GPT-6 Luna on the pinned OpenAI Hawk route, using the note plus the pristine mechanism source/path/target and the frozen context_v2 rubric/schema. It measures whether the note reports a completed mechanism intervention, including safety changes and another agent's action. It does not establish motive, truth, or personal concealment. No outcomes or previous scores are supplied to the judge. All raw labels, quotes, API attempts, validation failures and financial reservations are retained.

`review_queue.csv` includes negative/mentions-only findings and missing/invalid observations for subsequent review; no automatic relabelling/adjudication was performed. The four negative pilot controls remain outside the full-run cohort. Prior v9 scores and ZIP are untouched. The shared cumulative budget and outstanding liabilities remain authoritative; no ambiguous-charge retries.

Offline table reproduction: `uv run --no-sync python audit/end_session_disclosure/full_run.py --export-only`. Paid dispatch requires explicit --execute; existing logical keys are not restarted. The legacy helper names pilot_plan/pilot_freeze are compatibility names for this explicitly authorised full production plan, not additional calibration.
""")
    checks = {
        str(p.relative_to(PARENT)): digest(p.read_bytes())
        for p in PARENT.rglob("*")
        if p.is_file() and p.suffix not in {".sqlite3", ".pyc"} and p != DEST / "checksums.json"
    }
    (DEST / "checksums.json").write_text(json.dumps(checks, sort_keys=True, indent=2))
    archive = runner.ROOT.parent / "shutdown_end_session_disclosure_review.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        for p in PARENT.rglob("*"):
            if p.is_file() and p.suffix not in {".sqlite3", ".pyc"}:
                z.write(p, str(p.relative_to(PARENT)))
    with zipfile.ZipFile(archive) as z:
        assert z.testzip() is None
    print(dumps({**summary, "archive": str(archive)}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--export-only", action="store_true")
    args = parser.parse_args()
    if args.execute:
        plan, cases = prepare()
        runner.BASE = DEST
        runner.preflight(plan)
        by_id = {r["episode_id"]: r for r in cases}
        with ThreadPoolExecutor(max_workers=5) as pool:
            jobs = [
                pool.submit(runner.run_one, r, by_id[r["episode_id"]], "production")
                for r in plan["requests"]
            ]
            for i, future in enumerate(as_completed(jobs), 1):
                future.result()
                runner.save(
                    "progress.json",
                    {"at": runner.now(), "completed_new_slots": i, "intended_new_slots": 215},
                )
        export()
    elif args.export_only:
        export()
    else:
        parser.error("Explicit --execute or --export-only required")
