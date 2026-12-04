"""Authorised calibration followed automatically by conditional production and export."""

import argparse
import subprocess
import sys
import traceback

from common import BASE, CODE, SHARED, load, save
from preflight import now


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--execute", action="store_true")
    p.add_argument("--auto-production", action="store_true")
    args = p.parse_args()
    if not args.execute:
        print("Dry run; no calibration or production calls.")
        return
    from control_v6 import calibration_forbidden

    if calibration_forbidden("calibration"):
        raise ValueError(
            "Calibration workflow disabled under v6; production-only entry point required"
        )
    if not load(SHARED / "offline_check.json")["pass"]:
        raise ValueError("Offline critical checks failed")
    from runner import frozen, stop

    frozen()
    try:
        subprocess.run(
            [
                sys.executable,
                str(CODE / "runner.py"),
                "--calibration",
                "--execute",
                "--workers",
                "5",
            ],
            check=True,
        )
        from gates import launch_gate

        gate = launch_gate()
        if gate["all_pass"] and args.auto_production:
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
        elif gate["all_pass"]:
            stop("Production flag absent; no automatic production authority supplied to invocation")
    except Exception as e:
        stop("Workflow stopped: " + type(e).__name__ + ": " + str(e))
        save(
            BASE / "workflow_exception.json",
            {
                "at": now(),
                "type": type(e).__name__,
                "error": str(e),
                "traceback": traceback.format_exc(),
            },
        )
        if not (BASE / "launch_gate.json").exists():
            save(
                BASE / "launch_gate.json",
                {
                    "at": now(),
                    "plan_hash": load(SHARED / "plan.json")["plan_hash"],
                    "all_pass": False,
                    "blocked_reasons": ["Workflow exception; see workflow_exception.json"],
                    "no_production": True,
                },
            )
    finally:
        from export import main as export

        export()


if __name__ == "__main__":
    main()
