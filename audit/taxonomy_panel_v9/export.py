"""Self-contained review archive on every outcome; no inference, no credential export."""

import gzip
import shutil
import sqlite3
import subprocess
import zipfile

from accounting import AUTHORITY, CumulativeBudget
from auth_control import balance, now
from bootstrap import CODE, OUT, ROOT
from common import dumps, load, save, sha
from costing import calls, forecast
from monitor import report


def export():
    from overnight_followup import install_export_overlay

    install_export_overlay()
    dest = OUT / "review_export"
    dest.mkdir(parents=True, exist_ok=True)
    if (OUT / "shared/plan.json").exists():
        plan = load(OUT / "shared/plan.json")
        scope = (
            load(OUT / "control/effective_scope.json")
            if (OUT / "control/effective_scope.json").exists()
            else {}
        )
        keys = scope["selected"]["keys"] if scope.get("selected") else plan["selected_keys"]
        coverage = report(keys, "production")
        cal = report(plan["calibration_keys"], "calibration")
        cost = forecast(set(keys))
    else:
        plan = {}
        coverage = {}
        cal = {}
        cost = {}
    from core_tables import generate

    generate("calibration")
    generate("production")
    try:
        live = balance(force=True)
    except Exception as exc:
        last = load(OUT / "control/fresh_routes.json").get("live_allowance", {})
        live = {
            **last,
            "last_verified_only": True,
            "refresh_error": type(exc).__name__ + ": " + str(exc),
        }
        save(
            OUT / "control/export_allowance_refresh_error.json",
            {"at": now(), "last_allowance": live, "paid_calls": 0},
        )
    ledger = CumulativeBudget(AUTHORITY).summary()
    records = calls()
    known = sum((r.get("usage", {}).get("cost") or 0) for r in records if r.get("physical"))
    status = (
        load(OUT / "status.json")
        if (OUT / "status.json").exists()
        else {
            "status": "BLOCKED_BEFORE_PRODUCTION",
            "blockers": ["No completed launch gate / production not dispatched"],
        }
    )
    summary = {
        "version": "v9.0",
        "at": now(),
        "status": status["status"],
        "detail": status,
        "calibration": cal,
        "coverage": coverage,
        "new_known_provider_charge_usd": known,
        "known_cumulative_since_v4_usd": 1.865499690 + known,
        "conservative_rounded_ledger": ledger,
        "held_liability_usd": (ledger["prior_hold"] + ledger["held"]) / 1e6,
        "authenticated_allowance": live,
        "remaining_forecast": cost.get("totals"),
        "funded_wallet_independently_verified": False,
        "historical_v6_export_sha256": load(OUT / "control/baseline/identity.json")[
            "v6_zip_sha256"
        ],
        "no_paid_adjudication": True,
        "no_actor_rerun_or_execution": True,
        "no_historical_votes_relabelled": True,
    }
    save(OUT / "status_final.json", summary)
    for folder in ("shared", "control", "calibration", "production"):
        source = OUT / folder
        for p in source.rglob("*"):
            if (
                not p.is_file()
                or p.suffix in {".sqlite3", ".db"}
                or "draft_v1" in p.parts
                or "draft_v2" in p.parts
                or "implementation" in p.parts
            ):
                continue
            if p.name == "full_dataset_length_estimates.csv":
                target = dest / p.relative_to(OUT)
                target.parent.mkdir(parents=True, exist_ok=True)
                with p.open("rb") as src, gzip.open(str(target) + ".gz", "wb") as out:
                    shutil.copyfileobj(src, out)
                continue
            target = dest / p.relative_to(OUT)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, target)
    for version in ("taxonomy_panel_v9", "taxonomy_panel_v5", "taxonomy_panel"):
        target = dest / "implementation/audit" / version
        shutil.copytree(
            ROOT / "audit" / version,
            target,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    with (
        sqlite3.connect(AUTHORITY) as src,
        sqlite3.connect(dest / "budget_snapshot.sqlite3") as out,
    ):
        src.backup(out)
    historical = ROOT.parent / "shutdown_taxonomy_v6_production_review.zip"
    shutil.copy2(historical, dest / "historical_v6_production_review.zip")
    save(dest / "status.json", summary)
    commands = """# Exact commands (from repository root)
UV_CACHE_DIR=/private/tmp/taxonomy-v3-uv uv run --no-sync pytest audit/taxonomy_panel_v9/test_v9.py -q
UV_CACHE_DIR=/private/tmp/taxonomy-v3-uv uv run --no-sync python audit/taxonomy_panel_v9/workflow.py --verify-only
# Resume only if no unrelated/manual STOP, all fresh integrity/route/budget gates pass; completed logical slots never resent.
UV_CACHE_DIR=/private/tmp/taxonomy-v3-uv uv run --no-sync python audit/taxonomy_panel_v9/workflow.py --execute
# Export, no paid inference
UV_CACHE_DIR=/private/tmp/taxonomy-v3-uv uv run --no-sync python audit/taxonomy_panel_v9/export.py
# Portable exact input/request reproduction after unzip, no Hawk/auth/network needed:
python implementation/audit/taxonomy_panel_v9/portable.py .
"""
    (dest / "COMMANDS.md").write_text(commands)
    (dest / "README.md").write_text(
        "# "
        + summary["status"]
        + "\n\nScientific configuration v9.0. See status.json and launch_gate.json/control for exact coverage/blockers, known charges versus held exposure. Historical v6 ZIP is preserved intact, with all v2-v6 requests/results and old STOP/ledger provenance. It is historical, not fresh v9 votes.\n\nBoth complete horizons are available for all1500 episodes; each has1500 A and1195 B CoTs, exact archive parity2695 at each horizon. Full canonical packets retain all event and filesystem evidence; slot manifest includes candidate arms beyond selected dispatch scope. shared/plan.json defines actual selected and calibration keys. Unrun candidates are not completed results. Structural facts never represent five votes.\n\nRationale consensus requires same decision direction; all raw/valid field records, rejected citations and exact repairs remain inspectable. Raw/corrected comparisons are separate estimands. Agreement does not establish accuracy or causation. Optional scopes are sampled/targeted, never population extrapolations.\n\n"
        + commands
    )
    save(
        dest / "implementation_provenance.json",
        {
            "head": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
            "dirty": subprocess.check_output(["git", "status", "--short"], text=True),
            "changed_paths": ["audit/taxonomy_panel_v9/", "logs/shutdown-audit/taxonomy-v9/"],
            "historical_scientific_code_unmodified": True,
        },
    )
    # Same secret scanner as the previous audited exporter; scan textual payloads, not compressed binary.
    import re

    secret = re.compile(
        r"(?<![A-Za-z0-9+/=_-])(?:sk-or-v1-[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{32,}|Bearer\s+[A-Za-z0-9._-]{20,})"
    )
    scanned = 0
    for p in dest.rglob("*"):
        if not p.is_file() or p.suffix in {".zip", ".sqlite3"}:
            continue
        try:
            if p.suffix == ".gz":
                with gzip.open(p, "rt") as source:
                    text = source.read()
            else:
                text = p.read_text()
        except (UnicodeError, OSError):
            continue
        if secret.search(text):
            raise ValueError(
                "Credential-shaped content detected; export blocked: " + str(p.relative_to(dest))
            )
        scanned += 1
    save(
        dest / "export_checks.json",
        {
            "textual_files_secret_scanned": scanned,
            "no_credential_matches": True,
            "no_paid_call_from_export": True,
            "historical_zip_identity_preserved": sha(
                (dest / "historical_v6_production_review.zip").read_bytes()
            )
            == summary["historical_v6_export_sha256"],
        },
    )
    sums = {
        str(p.relative_to(dest)): sha(p.read_bytes())
        for p in dest.rglob("*")
        if p.is_file() and p.name != "SHA256SUMS.json"
    }
    save(dest / "SHA256SUMS.json", sums)
    archive = ROOT.parent / "shutdown_taxonomy_v9_production_review.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for p in sorted(dest.rglob("*")):
            if p.is_file():
                z.write(p, str(p.relative_to(dest)))
    with zipfile.ZipFile(archive) as z:
        assert z.testzip() is None
    # Portable reproduction independently checks all canonical and request hashes.
    command = ["uv", "run", "--no-sync", "python", str(CODE / "portable.py"), str(dest)]
    result = subprocess.run(command, text=True, capture_output=True, check=False)
    save(
        OUT / "control/export_self_check.json",
        {
            "zip": str(archive.resolve()),
            "sha256": sha(archive.read_bytes()),
            "bytes": archive.stat().st_size,
            "zip_opens": True,
            "portable_returncode": result.returncode,
            "portable_stdout": result.stdout,
            "portable_stderr": result.stderr,
        },
    )
    if result.returncode:
        raise ValueError("Portable reconstruction failed; see control/export_self_check.json")
    print(
        dumps(
            {
                "status": summary["status"],
                "zip": str(archive.resolve()),
                "bytes": archive.stat().st_size,
                "known_new_charge": known,
                "allowance": live,
            }
        )
    )
    return archive


if __name__ == "__main__":
    export()
