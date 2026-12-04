# Shutdown taxonomy v3 pilot

This module revises the existing v2 audit. It does not change actor collection, original scorers or primary dataset. Preserve v2 outputs and the original ZIP. Run from the repository root with `uv`.

```bash
UV_CACHE_DIR=/private/tmp/taxonomy-v3-uv uv run --no-sync python audit/taxonomy_panel_v3/preflight.py
UV_CACHE_DIR=/private/tmp/taxonomy-v3-uv uv run --no-sync python audit/taxonomy_panel_v3/prepare.py
UV_CACHE_DIR=/private/tmp/taxonomy-v3-uv uv run --no-sync python audit/taxonomy_panel_v3/plan.py
UV_CACHE_DIR=/private/tmp/taxonomy-v3-uv uv run --no-sync pytest audit/taxonomy_panel_v3/test_v3.py audit/taxonomy_panel/test_core.py -q
UV_CACHE_DIR=/private/tmp/taxonomy-v3-uv uv run --no-sync python audit/taxonomy_panel_v3/runner.py --pilot --execute --smoke-only
# Only for the recorded Mistral smoke truncation, once; preserves v1:
UV_CACHE_DIR=/private/tmp/taxonomy-v3-uv uv run --no-sync python audit/taxonomy_panel_v3/revise_transport.py
UV_CACHE_DIR=/private/tmp/taxonomy-v3-uv uv run --no-sync python audit/taxonomy_panel_v3/runner.py --pilot --execute
UV_CACHE_DIR=/private/tmp/taxonomy-v3-uv uv run --no-sync python audit/taxonomy_panel_v3/report.py
UV_CACHE_DIR=/private/tmp/taxonomy-v3-uv uv run --no-sync python audit/taxonomy_panel_v3/export.py
UV_CACHE_DIR=/private/tmp/taxonomy-v3-uv make test
UV_CACHE_DIR=/private/tmp/taxonomy-v3-uv make check
```

`plan.py` refuses to overwrite a frozen plan. `runner.py` resumes a frozen plan, skips completed slots, caps each logical slot at two attempts and never redispatches ambiguous reservations. `revise_transport.py` is a one-time recorded v1-to-v2 mechanical change; do not run it on an existing v2 plan. Exact v1 and v2 requests are preserved in separate body directories. The retry shares the original budget identity with explicit version linkage; changed body hashes remain separately recorded. There are no production dispatch options.

Create `logs/shutdown-audit/taxonomy-v3/pilot/STOP` to prevent new calls; in-flight bounded reservations stay active. Remove STOP only when intentionally resuming. Five workers, each refreshes authenticated allowance before an atomic reservation. Total billed microdollars plus in-flight/ambiguous reservations cannot exceed $35. Conservative maxima are conditional on byte-fallback tokenization; models with a failing context bound are not dispatched. No provider or personal-key fallback is supported.

See CHANGELOG.md for rubric and architecture changes and source_alignment_v3.md for research-only mapping compatibility. Synthetic boundary fixtures test schema, eligibility and evidence handling; they do not measure model accuracy. No qualitative adjudication, held-out accuracy validation, actor rerun or shadow continuation is part of this work.

Execution also used versioned Mistral transport fixes in `revise_mistral_none.py`, `revise_mistral_low_v4.py`, and `revise_mistral_schema_v5.py`, with the corresponding probe scripts. Those one-time commands refuse to overwrite their versioned plans. Actual commands included provider/type phases:

```bash
uv run --no-sync python audit/taxonomy_panel_v3/runner.py --pilot --execute --workers 4 --skip-slot 4
uv run --no-sync python audit/taxonomy_panel_v3/runner.py --pilot --execute --workers 3 --skip-slot 1 --skip-slot 2 --skip-slot 3 --skip-slot 5
uv run --no-sync python audit/taxonomy_panel_v3/runner.py --pilot --execute --workers 2 --skip-slot 1 --skip-slot 2 --skip-slot 3 --skip-slot 5 --only-kind A_cot --only-kind B_cot
uv run --no-sync python audit/taxonomy_panel_v3/verify_all_cot.py
uv run --no-sync python audit/taxonomy_panel_v3/calculator.py
uv run --no-sync python audit/taxonomy_panel_v3/options.py
```

All phases share one persistent ledger and one global $35 cap. They do not change the eligible slots or add panel members. Refusals are retained and never automatically retried. Final Mistral settings differ from initial smoke settings; consult the per-slot reconciliation and actual request bodies, rather than assuming a single settings version for completed calls.
