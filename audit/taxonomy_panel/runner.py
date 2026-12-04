"""Bounded orchestration with an injected, independently verified inference transport.

No paid transport is configured: the authenticated Hawk route could not be verified.
This module never falls back to a personal API key. CLI execution fails closed.
"""

from __future__ import annotations

import argparse
import json
import time
from decimal import ROUND_CEILING, Decimal
from pathlib import Path

from core import dumps, paid_gate, sha, validate_fields


def reservation(request, limits):
    """All output, including hidden reasoning, must fit an enforceable total cap."""
    required = [
        "verified",
        "all_output_tokens_capped",
        "input_usd_per_million",
        "output_usd_per_million",
        "overhead_usd",
        "max_output_tokens",
        "context_tokens",
        "input_token_bound",
    ]
    if (
        any(k not in limits for k in required)
        or limits["verified"] is not True
        or limits["all_output_tokens_capped"] is not True
    ):
        raise ValueError("Unverified route prices or hidden-reasoning cap")
    if limits["input_token_bound"] + limits["max_output_tokens"] > limits["context_tokens"]:
        raise ValueError("Untruncated input does not fit route context")
    values = [
        Decimal(str(limits[k]))
        for k in ["input_usd_per_million", "output_usd_per_million", "overhead_usd"]
    ]
    if any(not v.is_finite() or v < 0 for v in values):
        raise ValueError("Invalid price")
    charge = (
        limits["input_token_bound"] * values[0]
        + limits["max_output_tokens"] * values[1]
        + values[2] * 1_000_000
    )
    # Return microdollars rounded up, with a one-microdollar numerical margin.
    return int(charge.to_integral_value(rounding=ROUND_CEILING)) + 1


def append(path, row):
    import os

    with path.open("a") as file:
        file.write(dumps(row) + "\n")
        file.flush()
        os.fsync(file.fileno())


def run_one(
    *,
    packet,
    slot,
    request,
    model,
    limits,
    ledger,
    output,
    transport,
    balance,
    preflight,
    pilot_count,
    pilot,
    execute,
):
    paid_gate(preflight, pilot=pilot, execute=execute, manifest_count=pilot_count)
    if (output / "STOP").exists():
        return "stopped"
    amount = reservation(request, limits)
    fingerprint = sha(dumps({"request": request, "model": model, "limits": limits, "slot": slot}))
    logical = packet["episode_id"] + ":" + str(slot)
    attempt = ledger.reserve(logical, fingerprint, amount, balance())
    if attempt is None:
        return "already_complete"
    record = {
        "episode_id": packet["episode_id"],
        "judge_slot": slot,
        "model": model,
        "fingerprint": fingerprint,
        "request_sha256": sha(request),
        "attempt": attempt,
        "reserved_micro_usd": amount,
        "start_time": time.time(),
        "status": "dispatching",
    }
    append(output / "cost_ledger.jsonl", record)
    try:
        # Transport contract: exact fixed route, timeout, no implicit retry/fallback,
        # total output cap covers hidden reasoning; exact usage and charge receipt.
        receipt = transport(
            request=request,
            model=model,
            max_output_tokens=limits["max_output_tokens"],
            timeout=180,
            retries=0,
            fallback=False,
        )
        record.update(receipt)
        parsed = json.loads(receipt["raw_text"])
        validity = validate_fields(parsed, packet)
        complete = all(v["valid"] for v in validity.values())
        charge = receipt.get("charged_micro_usd")
        ledger.settle(logical, attempt, charge, complete=complete)
        record.update(status="complete" if complete else "field_errors", validation=validity)
        append(
            output / "judge_votes.jsonl",
            {
                "episode_id": packet["episode_id"],
                "judge_slot": slot,
                "model": model,
                "fingerprint": fingerprint,
                "fields": validity,
            },
        )
    except Exception as error:
        # Preserve exact returned receipt if parsing/validation failed. Timeouts are
        # ambiguous and NEVER release the reservation. At most one explicit retry.
        record.update(status="error", error=type(error).__name__ + ":" + str(error))
        append(
            output / "errors.jsonl",
            {"logical": logical, "attempt": attempt, "error": record["error"]},
        )
    record["end_time"] = time.time()
    append(output / "judge_calls.jsonl", record)
    append(output / "cost_ledger.jsonl", record)
    return record["status"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pilot", action="store_true", required=True)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--preflight", type=Path, required=True)
    args = parser.parse_args()
    preflight = json.loads(args.preflight.read_text())
    paid_gate(
        preflight,
        pilot=args.pilot,
        execute=args.execute,
        manifest_count=preflight.get("pilot_episode_count"),
    )
    raise SystemExit(
        "No authenticated, price-verified Hawk transport configured; no dispatch performed."
    )


if __name__ == "__main__":
    main()
