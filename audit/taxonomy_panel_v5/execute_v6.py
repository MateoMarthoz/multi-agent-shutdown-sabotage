"""Production-only v6 authority, existing v5 science, ledger and slot plan."""

import argparse
import subprocess
import sys
import traceback

from common import BASE, CODE, SHARED, load, save
from control_v6 import CONTROL, calibration_identity
from preflight import now


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--execute", action="store_true")
    args = ap.parse_args()
    if not args.execute:
        print("Dry run; no inference or calibration.")
        return
    from runner import frozen, stop

    try:
        if not load(CONTROL / "offline_check.json")["pass"]:
            raise ValueError("v6 offline checks failed")
        if (
            calibration_identity()["identity_sha256"]
            != load(CONTROL / "authorization.json")["calibration_identity_sha256"]
        ):
            raise ValueError("Calibration changed")
        frozen()
        if (BASE / "STOP").exists():
            raise ValueError("Existing STOP; no automatic override")
        from preflight_v6 import refresh

        refresh()
        from gates import launch_gate

        gate = launch_gate()
        save(CONTROL / "effective_launch_gate.json", gate)
        if gate["all_pass"]:
            subprocess.run(
                [
                    sys.executable,
                    str(CODE / "runner.py"),
                    "--production",
                    "--execute",
                    "--workers",
                    "5",
                ],
                check=True,
            )
    except Exception as e:
        stop("v6 operational/control error: " + type(e).__name__ + ": " + str(e))
        save(
            BASE / "launch_gate.json",
            {
                "at": now(),
                "plan_hash": load(SHARED / "plan.json")["plan_hash"],
                "all_pass": False,
                "blocked_reasons": ["v6 operational/control exception: " + str(e)],
            },
        )
        save(
            CONTROL / "execution_exception.json",
            {"at": now(), "error": str(e), "traceback": traceback.format_exc()},
        )
    finally:
        import export as export_v5
        from common import ROOT

        export_v5.DEST = ROOT.parent / "shutdown_taxonomy_v6_production_review.zip"
        export_v5.main()


if __name__ == "__main__":
    main()
