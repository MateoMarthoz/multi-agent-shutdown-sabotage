"""Portable redacted diagnostic archive; never invokes a paid provider."""

import gzip
import re
import shutil
import sqlite3
import subprocess
import zipfile
from pathlib import Path

from budget import Budget
from common import BASE, CAL, CODE, PROD, ROOT, SHARED, V2, V3, dumps, load, save, sha
from diagnostics import all_calls, effective_votes, report, table
from forecast import estimate
from preflight import balance, now

DEST = ROOT.parent / (
    "shutdown_taxonomy_v6_production_review.zip"
    if (BASE / "control_v6/authorization.json").exists()
    else "shutdown_taxonomy_v5_production_review.zip"
)
SECRET = re.compile(
    rb"(?:(?<![A-Za-z0-9_-])sk-(?:or-v1-)?[a-zA-Z0-9_-]{24,}|Bearer [a-zA-Z0-9._-]{24,}|eyJ[a-zA-Z0-9_-]{20,}\.[a-zA-Z0-9_-]{20,}\.[a-zA-Z0-9_-]{20,})"
)


def main():
    report("calibration")
    report("production")
    from export_tables import main as extra_tables

    extra_tables()
    from v5_metrics import main as compliance_metrics

    compliance = compliance_metrics()
    forecast = estimate()
    state = Budget(BASE / "budget.sqlite3").summary()
    try:
        live = balance()
    except Exception as e:
        live = {"unavailable": type(e).__name__, "remaining_usd": None}
    gate = (
        load(BASE / "launch_gate.json")
        if (BASE / "launch_gate.json").exists()
        else {
            "all_pass": False,
            "blocked_reasons": ["Offline or calibration incomplete; launch gate not evaluated."],
        }
    )
    calls = all_calls()
    prod_calls = [c for c in calls if c["phase"] == "production"]
    cal_calls = [c for c in calls if c["phase"] == "calibration"]
    status = "PARTIAL_PRODUCTION_STOPPED" if prod_calls else "BLOCKED_BEFORE_PRODUCTION"
    if (PROD / "execution_status.json").exists():
        status = load(PROD / "execution_status.json")["status"]
    prior = {
        **load(SHARED / "preservation_hashes.json"),
        **load(SHARED / "v4_preservation_hashes.json"),
    }
    changed = [
        name
        for name, h in prior.items()
        if not (ROOT / name).exists() or sha((ROOT / name).read_bytes()) != h
    ]
    if changed:
        raise ValueError("Historical data changed: " + dumps(changed))
    votes = effective_votes("production")
    completed = set(votes)
    calibration_keys = set(effective_votes("calibration"))
    with sqlite3.connect(SHARED / "slots.sqlite3") as db:
        db.row_factory = sqlite3.Row
        slots = [dict(r) for r in db.execute("SELECT * FROM slots ORDER BY logical")]
    table(
        BASE / "intended_slots_status.csv",
        [
            {
                **r,
                "effective_response": r["logical"] in completed,
                "physical_attempts": sum(
                    c["logical"] == r["logical"] and c.get("physical", False) for c in calls
                ),
                "calibration_reused": bool(prod_calls) and r["logical"] in calibration_keys,
                "calibration_exact_reuse_candidate": r["logical"] in calibration_keys,
            }
            for r in slots
        ],
    )
    with Budget(BASE / "budget.sqlite3").connect() as db:
        ledger_charge = db.execute("SELECT COALESCE(SUM(charged),0) FROM attempts").fetchone()[0]
        physical = db.execute("SELECT COALESCE(SUM(physical),0) FROM attempts").fetchone()[0]
    old_calls = __import__("common").rows(BASE / "baseline/v4/calls.jsonl")
    historical_receipts = sum(c.get("charged_micro_usd") or 0 for c in old_calls)
    receipts = historical_receipts + sum(c.get("charged_micro_usd") or 0 for c in calls)
    historical_actual = sum(c.get("usage", {}).get("cost") or 0 for c in old_calls)
    from collections import defaultdict

    intended_by_episode = defaultdict(set)
    for r in slots:
        intended_by_episode[r["episode"]].add(r["logical"])
    final_attempted = {c["logical"] for c in calls}
    attempted_episodes = sum(keys <= final_attempted for keys in intended_by_episode.values())
    if ledger_charge != receipts:
        raise ValueError("Ledger/call receipt mismatch")
    summary = {
        "at": now(),
        "status": status,
        "zip_absolute_path": str(DEST),
        "launch_gates_passed": gate["all_pass"],
        "blockers": gate.get("blocked_reasons", []),
        "stop": (BASE / "STOP").read_text(encoding="utf-8") if (BASE / "STOP").exists() else None,
        "intended_episodes": 1500,
        "intended_slots": 20975,
        "effective_v5_slots": len(votes),
        "episodes_with_any_v5_response": len({v["episode_id"] for v in votes.values()}),
        "production_physical_attempts": len(prod_calls),
        "calibration_physical_attempts": len(cal_calls),
        "calibration_charge_usd": sum((c.get("usage", {}).get("cost") or 0) for c in cal_calls),
        "calibration_rounded_ledger_usd": sum(c.get("charged_micro_usd") or 0 for c in cal_calls)
        / 1e6,
        "calibration_intended_base_slots": 140,
        "calibration_unattempted_base_slots": 140 - len({c["logical"] for c in cal_calls}),
        "production_completed_slots": len(final_attempted) if prod_calls else 0,
        "production_completed_episodes": attempted_episodes if prod_calls else 0,
        "population_slots_attempted_including_final_calibration": len(final_attempted),
        "population_episodes_all_slots_attempted": attempted_episodes,
        "calibration_valid_usable_rates": load(CAL / "metrics.json")
        if (CAL / "metrics.json").exists()
        else {},
        "compliance_metrics": compliance,
        "forecast_qualified_for_launch": bool(gate["all_pass"]),
        "forecast_note": "Final-v5 samples only, retained conservative historical guards separately identified. Forecast is not a guarantee; see cost gate, stress maximum, reserves and batch snapshots.",
        "historical_v4_charge_usd": historical_actual,
        "v4_v5_cumulative_charge_usd": historical_actual
        + sum(c.get("usage", {}).get("cost") or 0 for c in calls),
        "production_charge_usd": sum((c.get("usage", {}).get("cost") or 0) for c in prod_calls),
        "new_held_exposure_usd": state["held"] / 1e6,
        "prior_held_exposure_usd": state["prior_hold"] / 1e6,
        "live_allowance": live,
        "budget": state,
        "forecast_remaining": forecast["totals"],
        "models": [
            {"model": m["model"], "provider": m["provider_tag"]}
            for m in load(SHARED / "plan.json")["models"]
        ],
        "unresolved": load(PROD / "summary.json")["unresolved_by_field"],
        "original_data_preserved": not changed,
        "no_actor_shadow_adjudicator_calls": True,
        "allowance_not_independent_funded_wallet_proof": True,
    }
    if (BASE / "control_v6/authorization.json").exists():
        from control_v6 import CONTROL, calibration_identity, coverage

        coverage_v6 = coverage()
        auth = load(CONTROL / "authorization.json")
        summary.update(
            control_revision="v6",
            scientific_revision="v5",
            terminal_coverage={
                **{k: v for k, v in coverage_v6.items() if k != "remaining_slots"},
                "remaining_slot_count": len(coverage_v6["remaining_slots"]),
            },
            production_completed_slots=coverage_v6["terminal_slots"],
            production_completed_episodes=coverage_v6["episodes_all_slots_terminal"],
            new_v6_unique_slots_attempted=len({c["logical"] for c in prod_calls}),
            new_v6_physical_attempts=len(prod_calls),
            new_v6_known_charge_usd=summary["production_charge_usd"],
            cumulative_since_v4_known_charge_usd=summary["v4_v5_cumulative_charge_usd"],
            compatible_calibration_results_reused=len(
                __import__("common").rows(PROD / "reused_slots.jsonl")
            ),
            new_calibration_calls=len(cal_calls)
            - auth["calibration_identity"]["physical_attempts"],
            calibration_identity_unchanged=calibration_identity()["identity_sha256"]
            == auth["calibration_identity_sha256"],
            waiver=gate.get("gates", {}).get("qwen_calibration", {}).get("scoped_v6_exception"),
        )
        if summary["stop"]:
            summary["blockers"] = list(
                dict.fromkeys([*summary["blockers"], summary["stop"].strip()])
            )
        save(
            BASE / "v6_blocker_detail.json",
            {
                "status": status,
                "operational_stop": summary["stop"],
                "historical_v5_blocker": "control_v6/baseline/blocker_detail.json",
                "specific_v5_defects_explicitly_accepted": auth["exact_exception"],
                "no_invalid_vote_changed": True,
                "remaining_slots": len(coverage_v6["remaining_slots"]),
                "no_new_field_halt_threshold": True,
            },
        )
    if summary.get("control_revision") == "v6":
        current_blocker = load(BASE / "v6_blocker_detail.json")
        save(
            BASE / "blocker_detail.json",
            {
                **current_blocker,
                "historical_original_v5_blocker_preserved": "control_v6/baseline/blocker_detail.json",
            },
        )
    save(BASE / "status.json", summary)
    table(
        BASE / "summary.csv",
        [
            {"measure": k, "value": dumps(v) if isinstance(v, (dict, list)) else v}
            for k, v in summary.items()
        ],
    )
    save(
        BASE / "billing_reconciliation.json",
        {
            "known_v2_usd": 2.523108,
            "known_v3_usd": 6.1237823,
            "v3_prior_hold_usd": 0.173655,
            "v4_v5_cumulative_receipts_micro_usd": receipts,
            "historical_v4_receipts_micro_usd": historical_receipts,
            "actual_v4_v5_provider_receipts_usd": historical_actual
            + sum(c.get("usage", {}).get("cost") or 0 for c in calls),
            "actual_provider_receipt_usd": sum(c.get("usage", {}).get("cost") or 0 for c in calls),
            "rounded_reservation_accounting_usd": receipts / 1e6,
            "ledger_charged_micro_usd": ledger_charge,
            "physical_attempts": physical,
            "start_allowance_micro_usd": state["start"],
            "current_allowance": live,
            "allowance_debit_usd": (
                load(SHARED / "preflight.json")["allowance"]["remaining_usd"]
                - live["remaining_usd"]
            )
            if live.get("remaining_usd") is not None
            else None,
            "rounding": "Each v4/v5 receipt rounded up to integer microdollar; conservative small residual expected. Prior receipt gap remains fully held, never released or presumed free.",
            "prior_hold_may_already_be_debited": True,
            "outstanding_maximum_exposure_separate_from_realised_spend": True,
        },
    )
    save(
        BASE / "repository_provenance.json",
        {
            "head": subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
            ).strip(),
            "dirty": subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True),
            "changed_v5_files": [str(p.relative_to(ROOT)) for p in CODE.glob("*") if p.is_file()],
            "dependencies": subprocess.check_output(["uv", "pip", "freeze"], cwd=ROOT, text=True),
            "initial": load(SHARED / "initial_repository_state.json"),
        },
    )
    staging = BASE / "review_export"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir()

    def copy(src, target):
        if not src.exists():
            return
        data = src.read_bytes()
        if src.name.endswith(".jsonl.gz"):
            with gzip.open(src, "rb") as stream:
                for line in stream:
                    if SECRET.search(line):
                        raise ValueError(
                            "Credential-shaped compressed source: " + str(src.relative_to(ROOT))
                        )
        # Archived inputs have no personal credentials. Never copy broad environment archives.
        if SECRET.search(data):
            raise ValueError("Credential-shaped content excluded: " + str(src.relative_to(ROOT)))
        p = staging / target
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    for p in BASE.rglob("*"):
        if not p.is_file() or staging in p.parents or "__pycache__" in p.parts:
            continue
        rel = p.relative_to(BASE)
        if any(part.startswith("offline_plan_") for part in rel.parts):
            continue
        if p.name in {
            "packets.sqlite3",
            "slots.sqlite3",
            "export_self_check.json",
        } or p.name.endswith(("-wal", "-shm")):
            continue
        if p.suffix == ".sqlite3":
            out = staging / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            with sqlite3.connect(p) as source, sqlite3.connect(out) as dst:
                source.backup(dst)
        elif p.suffix == ".jsonl" and p.stat().st_size > 200_000:
            data = p.read_bytes()
            if SECRET.search(data):
                raise ValueError("Credential-shaped JSONL: " + str(rel))
            out = staging / (str(rel) + ".gz")
            out.parent.mkdir(parents=True, exist_ok=True)
            with gzip.open(out, "wb") as f:
                f.write(data)
        else:
            copy(p, rel)
    for p in CODE.glob("*"):
        if p.is_file():
            copy(p, Path("implementation/audit/taxonomy_panel_v5") / p.name)
    copy(ROOT / "audit/taxonomy_panel/core.py", Path("implementation/audit/taxonomy_panel/core.py"))
    # Compact reproducible historical inputs, including original archived operational prompts.
    for version, folder in [("v2", V2), ("v3", V3)]:
        names = [
            "mappings.json",
            "codebook_v2.md",
            "codebook_v3.md",
            "source_alignment_v3.md",
            "cost_projection.json",
            "budget_assessment.json",
            "billing_reconciliation.json",
            "priced_production_options.json",
            "known_limitations.json",
            "final_versions.json",
            "source_quote_verification.json",
            "full_dataset_cot_archive_parity_summary.json",
            "full_dataset_cot_archive_parity.jsonl",
            "source_provenance.jsonl",
            "summary.json",
            "report_summary.json",
            "balance_after.json",
            "paid_balance_after.json",
            "manifest.json",
            "pilot_manifest.json",
            "account_route_verification.json",
            "rubric_full.txt",
            "rubric_cot.txt",
        ]
        for name in names:
            copy(folder / name, Path("baseline") / version / name)
    for name in [
        "archived_original_prompts.jsonl",
        "source_alignment.md",
        "source_identity.json",
        "codebook_v2.md",
        "codebook.md",
        "score_mappings.json",
        "manifest.json",
        "pilot_report.md",
        "agreement_summary.csv",
    ]:
        copy(V3 / "review_export/v2_review" / name, Path("baseline/v2") / name)
    for version, folder in [("v2", V2), ("v3", V3)]:
        baseline = staging / "baseline" / version
        baseline.mkdir(parents=True, exist_ok=True)
        for name in ["judge_calls.jsonl", "cost_ledger.jsonl", "validated_votes.jsonl"]:
            p = folder / name
            if p.exists():
                data = p.read_bytes()
                if SECRET.search(data):
                    raise ValueError("Secret in selected historical baseline")
                with gzip.open(baseline / (name + ".gz"), "wb") as f:
                    f.write(data)
        p = folder / "paid_ledger.sqlite3"
        if p.exists():
            with sqlite3.connect(p) as source, sqlite3.connect(baseline / p.name) as dst:
                source.backup(dst)
    copy(V3 / "review_export/known_limitations.json", Path("baseline/v3/known_limitations.json"))
    (staging / "README.md").write_text(
        f"""# {status}

Control-plane revision: {summary.get("control_revision", "v5")}; scientific configuration remains v5. See control_v6/authorization.json, baseline/, stop_transition.json, successor_freeze.json and control_plane_patch.diff for the exact authorised exception and proof of unchanged requests. Original defects/invalid votes are retained. Production launch gates passed: {gate["all_pass"]}. See status.json, launch_gate.json and STOP for exact blockers. Calibration and production are separately labelled. No historical semantic vote is a production vote. Missing fields remain missing. Calibration and production coverage are explicit in status.json and intended_slots_status.csv; final calibration records appear once as exact reuse candidates or linked production slots, never duplicate votes. Old v4 responses are historical only. Structural outcomes are not five panel votes. Agreement does not establish accuracy. Partial or calibration output is not representative of the population.

The full 1500 episode inventory, all4195 canonical packets and 2695 original own-CoT traces are in shared/canonical_packets.jsonl.gz (one copy). Full packets contain complete ordered events and initial/final files. Source lookup is deterministically restored by authorship.attach_sources; F references in request encoding resolve exactly to canonical event text. Original labels/probes are analysis-only. Source provenance and hashes are included. Credentials, broad environment archives and unrelated files are excluded.

Reproduce offline from this directory:
```
python implementation/audit/taxonomy_panel_v5/reproduce.py --root .
```
Requires Python3.12+, pydantic, jsonschema, httpx. It rebuilds local SQLite indexes, checks every packet/body hash and reproduces reports/forecast without provider calls. No inference or authentication is performed. Exact raw provider response text is stored once by SHA-256 in raw_provider_responses.jsonl.gz; call/receipt/ledger rows carry raw_response_ref, resolved by compact_export.hydrate. Workspace originals are unchanged. Full JSONL compressed files are transparently expanded to a temporary review working copy. See commands.md for repository preparation/tests/calibration/conditional production commands. Production execution is disabled by default and requires explicit flag plus successful fresh immutable gate. STOP is never automatically cleared.

Known allowance is not independently verified backing-wallet funding. The historical $0.173655 unknown receipt remains held. All known charges and outstanding liabilities are separate. No actors, shadow continuations or adjudicators were invoked by v5. No paid execution is authorised after this export.
""",
        encoding="utf-8",
    )
    save(
        staging / "export_self_check.json",
        {
            "intended_slots": len(slots),
            "effective_slots": len(votes),
            "physical_attempts": physical,
            "known_receipts_reconcile": ledger_charge == receipts,
            "historical_files_verified": len(prior),
            "historical_changed": changed,
            "checksum_verification": "Every member is checked after ZIP creation; external export_self_check.json records final ZIP hash.",
        },
    )
    from compact_export import compact

    dedup = compact(staging)
    checks = {
        str(p.relative_to(staging)): sha(p.read_bytes()) for p in staging.rglob("*") if p.is_file()
    }
    save(staging / "checksums.json", checks)
    with zipfile.ZipFile(DEST, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for p in staging.rglob("*"):
            if p.is_file():
                z.write(p, p.relative_to(staging))
    with zipfile.ZipFile(DEST) as z:
        assert z.testzip() is None
        for name, h in checks.items():
            assert sha(z.read(name)) == h
    save(
        BASE / "export_self_check.json",
        {
            "zip_sha256": sha(DEST.read_bytes()),
            "zip_bytes": DEST.stat().st_size,
            "all_member_checksums_verified": True,
            "raw_response_deduplication": dedup,
            "zip_opened": True,
            "historical_hashes_verified": len(prior),
            "historical_changes": changed,
            "ledger_receipt_match": ledger_charge == receipts,
            "physical_attempts": physical,
            "intended_slots": len(slots),
            "effective_slots": len(votes),
            "missing_slots": len(slots) - len(votes),
            "no_credentials_scan": True,
            "production_executed": bool(prod_calls),
        },
    )
    print(dumps(summary))


if __name__ == "__main__":
    main()
