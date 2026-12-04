"""Build and verify one portable, credential-free diagnostic review bundle."""

import re
import shutil
import sqlite3
import subprocess
import zipfile
from collections import Counter
from datetime import UTC, datetime

from common import CODE, OUT, ROOT, V2, dumps, load, rows, save, sha
from preflight import balance

ZIP = ROOT.parent / "shutdown_taxonomy_v3_pilot_review.zip"
BUNDLE = OUT / "review_export"


def main():
    plan = load(OUT / "paid_plan.json")
    before = plan["allowance_before"]["remaining_usd"]
    after = balance()
    save(OUT / "balance_after.json", {"verified_at": datetime.now(UTC).isoformat(), **after})
    calls = rows(OUT / "judge_calls.jsonl")
    with sqlite3.connect(OUT / "paid_ledger.sqlite3") as c:
        attempts = c.execute(
            "SELECT logical,attempt,fingerprint,reserved,charged,status FROM attempts ORDER BY logical,attempt"
        ).fetchall()
    assert len(attempts) == len(calls), (
        "Pending/ambiguous call requires explicit review before final export"
    )
    receipts = {(c["logical_key"], c["attempt"]): c for c in calls}
    assert len(receipts) == len(calls)
    for key, attempt, fingerprint, reserve, charge, _status in attempts:
        r = receipts[(key, attempt)]
        assert charge == r.get("charged_micro_usd")
        assert fingerprint == r.get("budget_identity_sha256", r["body_sha256"])
        assert sha(dumps(load(OUT / r["body_path"]))) == r["body_sha256"]
        assert charge is None or charge <= reserve
    actual = sum(r.get("usage", {}).get("cost", 0) or 0 for r in calls)
    rounded = sum(a[4] or 0 for a in attempts)
    active = sum(a[3] for a in attempts if a[4] is None)
    assert rounded + active <= 35_000_000
    assert actual <= 35
    allowance_delta = before - after["remaining_usd"]
    unreconciled_debit = allowance_delta - actual
    assert -0.01 <= unreconciled_debit <= active / 1e6 + 0.01, (allowance_delta, actual, active)
    billing_status = (
        "ALL_RECEIPTS_RECONCILED"
        if not active
        else "ALLOWANCE_CHECKED_UNRECEIPTED_ATTEMPT_FULLY_RESERVED"
    )
    preservation = load(OUT / "v2_preservation_hashes.json")
    for path, expected in preservation.items():
        assert sha((ROOT.parent / path).read_bytes()) == expected, "V2 changed: " + path
    requests = {r["logical_key"] for r in plan["requests"]}
    assert len(requests) == 420
    assert {c["logical_key"] for c in calls} <= requests
    summary = load(OUT / "report_summary.json")
    completed = {a[0] for a in attempts if a[5] == "complete"}
    coverage = Counter(c["kind"] for c in {r["logical_key"]: r for r in calls}.values())
    timeline = []
    for c in calls:
        timeline.append((c["started"], 1))
        timeline.append((c["finished"], -1))
    running, max_inflight = 0, 0
    for _, change in sorted(timeline, key=lambda r: (r[0], r[1])):
        running += change
        max_inflight = max(max_inflight, running)
    receipt = {
        "verified_at": datetime.now(UTC).isoformat(),
        "expected_slots": 420,
        "attempts": len(calls),
        "completed_slots": len(completed),
        "attempted_slots": len({c["logical_key"] for c in calls}),
        "coverage_by_type": dict(coverage),
        "known_provider_receipt_charge_usd": actual,
        "billing_status": billing_status,
        "unreceipted_allowance_debit_usd": unreconciled_debit,
        "ledger_rounded_charge_usd": rounded / 1e6,
        "ledger_active_reservations_usd": active / 1e6,
        "rounding_surplus_usd": rounded / 1e6 - actual,
        "allowance_before_usd": before,
        "allowance_after_usd": after["remaining_usd"],
        "allowance_debit_usd": allowance_delta,
        "allowance_charge_difference_usd": allowance_delta - actual,
        "pilot_cap_usd": 35,
        "maximum_observed_inflight_calls": max_inflight,
        "refusals_not_retried": all(
            sum(x["logical_key"] == c["logical_key"] for x in calls) == 1
            for c in calls
            if c.get("finish_reason") == "content_filter"
        ),
        "v2_files_verified_unchanged": len(preservation),
        "no_production_calls": True,
        "no_actor_execution": True,
        "scope": "engineering diagnostic pilot; no formal accuracy validation or qualitative adjudication",
    }
    from common import jsonl

    slot_index = []
    for request in plan["requests"]:
        actuals = [c for c in calls if c["logical_key"] == request["logical_key"]]
        slot_index.append(
            {
                "logical_key": request["logical_key"],
                "episode_id": request["episode_id"],
                "kind": request["kind"],
                "slot": request["slot"],
                "attempts": [
                    {
                        "attempt": c["attempt"],
                        "body_path": c["body_path"],
                        "body_sha256": c["body_sha256"],
                        "status": c["status"],
                        "charged_micro_usd": c.get("charged_micro_usd"),
                        "transport_version": c.get("transport_version", 1),
                    }
                    for c in actuals
                ],
                "completed": request["logical_key"] in completed,
                "current_frozen_body_sha256": request["body_sha256"],
                "budget_identity_sha256": request.get(
                    "budget_identity_sha256", request["body_sha256"]
                ),
                "note": "Completed earlier-version slots retained; later mechanical revisions never cause another panel vote.",
            }
        )
    jsonl(OUT / "slot_reconciliation.jsonl", slot_index)
    save(OUT / "billing_reconciliation.json", receipt)
    # Keep earlier bundles if re-exporting; no loss of work.
    if BUNDLE.exists():
        old = BUNDLE.with_name(
            "review_export_previous_" + datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        )
        BUNDLE.rename(old)
    (BUNDLE / "v3").mkdir(parents=True)
    exclude = {
        "hawk_catalogue.json",
        "hawk_prices.json",
        "review_export",
        "STOP",
        "zip_receipt.json",
        "export.log",
    }
    for p in OUT.iterdir():
        if p.name in exclude or p.name.startswith("review_export_previous_"):
            continue
        if p.is_dir():
            shutil.copytree(
                p, BUNDLE / "v3" / p.name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
            )
        else:
            shutil.copy2(p, BUNDLE / "v3" / p.name)
    shutil.copytree(V2 / "paid_review_export", BUNDLE / "v2_review")
    # Needed for explicit 1500 identities and frozen v2 comparison.
    for name in (
        "full_input_index.json",
        "pilot_selection.json",
        "saved_original_scores.jsonl",
        "source_provenance.jsonl",
        "paid_progress.json",
        "paid_plan.json",
        "paid_ledger.sqlite3",
        "cost_ledger.jsonl",
        "judge_calls.jsonl",
        "judge_votes.jsonl",
        "errors.jsonl",
    ):
        shutil.copy2(V2 / name, BUNDLE / "v2_review" / name)
    impl = BUNDLE / "implementation/audit"
    shutil.copytree(
        CODE, impl / "taxonomy_panel_v3", ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
    )
    shutil.copytree(
        ROOT / "audit/taxonomy_panel",
        impl / "taxonomy_panel",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shutil.copy2(ROOT / "pyproject.toml", BUNDLE / "implementation/pyproject.toml")
    shutil.copy2(ROOT / "uv.lock", BUNDLE / "implementation/uv.lock")
    import importlib.metadata

    (BUNDLE / "requirements-review.txt").write_text(
        "\n".join(
            name + "==" + importlib.metadata.version(name)
            for name in ("jsonschema", "pydantic", "httpx")
        )
        + "\n",
        encoding="utf-8",
    )
    selected = {m["model"].removeprefix("openrouter/") for m in plan["models"]}
    considered = selected | {"cohere/command-a-plus", "qwen/qwen3.8-max", "qwen/qwen3.8-flash"}
    catalogue = [
        r
        for r in load(OUT / "hawk_catalogue.json")
        if r["name"].removeprefix("openrouter/") in considered and r.get("provider") == "openrouter"
    ]
    save(BUNDLE / "v3/authenticated_selected_catalogue.json", catalogue)
    prices = [
        r
        for r in load(OUT / "hawk_prices.json")
        if r.get("model", "").removeprefix("openrouter/") in considered
        and r.get("provider") == "openrouter"
    ]
    save(BUNDLE / "v3/authenticated_selected_prices.json", prices)
    # Reproducibility without sharing unrelated dirty source content.
    tracked_status = subprocess.check_output(["git", "status", "--short"], cwd=ROOT, text=True)
    changed = {
        str(p.relative_to(ROOT)): sha(p.read_bytes())
        for p in CODE.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    }
    changed["README.md"] = sha((ROOT / "README.md").read_bytes())
    dirty_paths = [
        line[3:] for line in tracked_status.splitlines() if line and not line.startswith("??")
    ]
    provenance = {
        "head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "dirty_state": tracked_status,
        "changed_by_v3": changed,
        "existing_dirty_tracked_hashes": {
            p: sha((ROOT / p).read_bytes())
            for p in dirty_paths
            if (ROOT / p).is_file() and p != "README.md"
        },
        "existing_untracked_modules_not_modified": [
            "src/multi_agent_shutdown_sabotage/overnight.py",
            "src/multi_agent_shutdown_sabotage/overnight_inventory.py",
            "tests/test_overnight.py",
        ],
        "v2_source_and_data_preserved": True,
        "no_commit_or_push": True,
        "actual_paths": {
            "code": str(CODE),
            "outputs": str(OUT),
            "original_v2": str(V2),
            "zip": str(ZIP),
        },
    }
    save(BUNDLE / "provenance.json", provenance)
    (BUNDLE / "implementation/root_README_v3.diff").write_text(
        subprocess.check_output(["git", "diff", "--", "README.md"], cwd=ROOT, text=True),
        encoding="utf-8",
    )
    limitations = [
        "One Mistral terminal upstream stream interruption lacked a cost receipt. Its entire original reservation remains held; any authorized second attempt is separately billed/reserved. OpenRouter generation detail requires provider credentials unavailable through Hawk's exposed route; no personal key or Hawk bearer was sent to OpenRouter. Allowance changes and known receipts are reconciled separately; no zero-cost assumption for the unreceipted attempt.",
        "Agreement and mappings do not establish accuracy or statistical independence; ChatGPT should review results before authorising production.",
        "Pilot uses the same 15 random and 15 stress episodes; diagnostic paired comparison, not representative accuracy validation.",
        "V2 full packets contained old script_disabled_check bookkeeping, removed in v3; this additionally qualifies comparisons.",
        "Mistral settings vary across preserved completed v1-v4 calls and final low-effort strict-schema v5. Catalogue-advertised none was rejected by the provider. Per-call request bodies/usage are authoritative; final-setting cost calibration excludes earlier Mistral configurations.",
        "Exact quote/reference validation establishes textual support, not semantic correctness. Unique exact ID repair is mechanical; no approximate quote normalization or paid repair.",
        "Original principal-ID parity cannot be independently recovered from redacted v2 /auth/me. Current login, original gateway, matching permission scopes and exact preflight allowance support continuity; account_route_verification.json states limits.",
        "Assigned allowance is not independently verified funded wallet or grant eligibility; previously authorised scope retained. Concurrent external spend is possible.",
        "Full-dataset calibration is an estimate; fixed refusal fees and retry assumptions are separately modeled; strict byte-bound reservations require byte-fallback tokenization. Theoretical maxima exceed allowance. Context-bound failures require verified tokenizer or route changes before production.",
        "No missing CoT imputed negative; no task completion judge added. Existing structural task/probe information is retained analysis-only.",
        "Original .eval archives are not duplicated. Prepared canonical/isolated evidence for every eligible request is included in all_request_inputs.jsonl, along with all 1500 frozen identities/source hashes. All pilot calls, responses and analysis-only comparison artifacts are self-contained. Re-running extraction parity requires original repository .eval archives; prompt-length, aggregate and cost reproduction does not.",
        "The concise codebook/prompt schemas were frozen before calls. The separate change log and renewed source note were written during smoke; baseline v2 source alignment was already preserved. No semantic rubric changed after calls began.",
    ]
    save(BUNDLE / "known_limitations.json", limitations)
    projection = load(OUT / "cost_projection.json")
    (BUNDLE / "README.md").write_text(
        f"""# Shutdown taxonomy v3 pilot review

Status: {len(completed)}/420 logical slots completed; {len(calls)} paid attempts. Coverage by type: {dumps(dict(coverage))}.

Five judges: {", ".join(m["model"] + " via " + m["provider_tag"] for m in plan["models"])}.

Known provider receipts ${actual:.9f}; held unreceipted reservation ${active / 1e6:.6f}; observed allowance debit ${allowance_delta:.9f}; rounded known ledger ${rounded / 1e6:.6f}; remaining assigned allowance ${after["remaining_usd"]:.9f}. The allowance is not proof of a funded backing wallet. $35 pilot cap includes every failure and retry. No production or actor calls were made.

Full-scale expected forecast ${projection["totals"]["expected_usd"]:.2f}, conservative ${projection["totals"]["conservative_usd"]:.2f}; stress ${projection["totals"]["stress_usd"]:.2f}. Forecasts are estimates; see exact assumptions and priced future options. No production run is authorised by this review.

Start with `v3/billing_reconciliation.json`, `v3/report_summary.json`, `v3/agreement_by_role_field.csv`, `v3/individual_fields.csv`, `v3/aggregates.jsonl`, `v3/cost_projection.json` and `known_limitations.json`. The evidence and raw responses are in `v3/pilot_full_packets.jsonl`, `v3/pilot_cot_packets.jsonl`, `v3/request_bodies*/`, `v3/judge_calls.jsonl` and `v3/judge_votes.jsonl`. `revalidated_attempts.jsonl` retains original and repaired field validation. `disputed_case_index.jsonl` is a mechanical disagreement index, not an interpretation or adjudication.

`v2_review/` contains copied v2 summaries, raw calls, failures, scores, ledgers, original prompt archive and source alignment. Original v2 artifacts remain unaltered; one ancillary portable source copy has a key-shaped literal redacted, documented in `redaction_manifest.json`. Old labels and correction probes are analysis-only and were never included in v3 judge requests. Input selection strata are withheld from judges.

`implementation/` contains both audit implementations, tests, exact prompt text and dependency lock. `provenance.json` records HEAD, dirty-state hashes and actual paths. `v3/v2_preservation_hashes.json` verifies existing v2 work byte-for-byte. Complete checksums are in `checksums.json`.

## Offline reproduction

With the supplied Python dependencies installed, run from an extracted bundle:

```bash
python implementation/audit/taxonomy_panel_v3/reproduce_review.py /absolute/path/to/extracted_bundle
```

This recomputes field validation, aggregation, comparisons and forecast from the review artifacts without API calls. It overwrites derived review tables only. Prepared full-dataset evidence is included so exact prompt lengths and projections also reproduce offline. Re-running extraction from .eval requires original repository archives, which are not duplicated.

## Scope

This is a cost, implementation and interpretability pilot. No qualitative relabelling, manual adjudication or formal accuracy validation was conducted. ChatGPT will analyse the evidence. Definitions claim compatibility with the operational rubric, not demonstrated validity.
""",
        encoding="utf-8",
    )
    shutil.copy2(CODE / "CHANGELOG.md", BUNDLE / "CHANGELOG.md")
    shutil.copy2(CODE / "README.md", BUNDLE / "commands.md")
    # Redact one key-shaped literal in an ancillary portable source copy only.
    # Never alter original v2 artifacts or any actual episode packet/request.
    redactions = []
    ancillary = BUNDLE / "v2_review/reference_source/protocol/env.py"
    if ancillary.exists():
        original_bytes = ancillary.read_bytes()
        redacted_bytes, n = re.subn(
            rb"sk-or-v1-[a-fA-F0-9]{40,}",
            b"sk-or-v1-REDACTED_IN_PORTABLE_REFERENCE_COPY",
            original_bytes,
        )
        if n:
            ancillary.write_bytes(redacted_bytes)
            redactions.append(
                {
                    "path": str(ancillary.relative_to(BUNDLE)),
                    "original_sha256": sha(original_bytes),
                    "portable_sha256": sha(redacted_bytes),
                    "replacements": n,
                    "reason": "Hardcoded key-shaped literal in ancillary environment source; do not assume it is harmless because it is pinned. Original v2/source files remain byte-for-byte unchanged. No actual packet, request, response or controlling source quote changed.",
                }
            )
    save(BUNDLE / "redaction_manifest.json", redactions)
    # Detect real credential formats, not scenario token variable names.
    secrets = [
        re.compile(rb"sk-or-v1-[a-fA-F0-9]{40,}"),
        re.compile(rb'(?i)authorization["\s:]+Bearer\s+[A-Za-z0-9._~-]{20,}'),
        re.compile(rb"eyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}"),
    ]
    suspicious = []
    for p in BUNDLE.rglob("*"):
        if p.is_file() and p.suffix not in {".sqlite3", ".png", ".pdf", ".zip"}:
            data = p.read_bytes()
            if any(pattern.search(data) for pattern in secrets):
                suspicious.append(str(p.relative_to(BUNDLE)))
    assert not suspicious, "Possible credentials: " + str(suspicious)
    required = [
        "README.md",
        "provenance.json",
        "v3/codebook_v3.md",
        "v3/mappings.json",
        "v3/paid_plan.json",
        "v3/pilot_full_packets.jsonl",
        "v3/pilot_cot_packets.jsonl",
        "v3/full_dataset_model_request_lengths.csv",
        "v3/cost_projection.json",
        "v3/validated_votes.jsonl",
        "v3/billing_reconciliation.json",
        "v2_review/judge_calls.jsonl",
        "v2_review/archived_original_prompts.jsonl",
        "implementation/audit/taxonomy_panel_v3/test_v3.py",
    ]
    assert all((BUNDLE / p).exists() for p in required)
    checks = {
        str(p.relative_to(BUNDLE)): sha(p.read_bytes())
        for p in sorted(BUNDLE.rglob("*"))
        if p.is_file()
    }
    save(BUNDLE / "checksums.json", checks)
    if ZIP.exists():
        previous = ZIP.with_name(
            ZIP.stem + ".previous-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%S") + ".zip"
        )
        ZIP.rename(previous)
    with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for p in sorted(BUNDLE.rglob("*")):
            if p.is_file():
                z.write(p, str(p.relative_to(BUNDLE)))
    with zipfile.ZipFile(ZIP) as z:
        assert z.testzip() is None
        assert all(p in z.namelist() for p in required)
        assert all(sha(z.read(name)) == digest for name, digest in checks.items())
    save(
        OUT / "zip_receipt.json",
        {
            "path": str(ZIP),
            "sha256": sha(ZIP.read_bytes()),
            "bytes": ZIP.stat().st_size,
            "files": len(checks) + 1,
            "opens": True,
            "required_files_pass": True,
            "checksums_pass": True,
            "credential_patterns_pass": True,
            "billing": receipt,
        },
    )
    print(
        dumps(
            {
                "zip": str(ZIP),
                "status": "EXECUTED_WITH_FAILURES"
                if len({c["logical_key"] for c in calls}) == 420
                else "PARTIAL",
                "billing": receipt,
                "summary": summary,
            }
        )
    )


if __name__ == "__main__":
    main()
