"""Operational circuit causes are immutable until explicitly checked cooldown recovery."""

import copy
import json
from datetime import UTC, datetime


def provider_fault(receipt, http_status=200):
    receipt = receipt if isinstance(receipt, dict) else {}
    http_status = http_status or 200
    choice = (receipt.get("choices") or [{}])[0]
    error = receipt.get("error") or choice.get("error")
    explicit = bool(error) or choice.get("finish_reason") == "error" or http_status >= 500
    if not explicit:
        return None
    error = error if isinstance(error, dict) else {"message": str(error or "Provider error finish")}
    try:
        code = int(error.get("code", http_status if http_status >= 400 else 502))
    except (ValueError, TypeError):
        code = 502
    return {
        "kind": "upstream_transport",
        "code": code,
        "message": error.get("message", "Provider stream interrupted"),
        "recoverable": code in {408, 429, 500, 502, 503, 504},
    }


def failure_cause(result):
    fault = result.get("upstream_fault")
    if not fault:
        try:
            fault = provider_fault(
                json.loads(result.get("raw_response", "{}")), result.get("http_status", 200)
            )
        except (ValueError, TypeError):
            fault = provider_fault({}, result.get("http_status", 200))
    if fault:
        return fault
    if result.get("status") == "ambiguous" and any(
        name in result.get("error", "")
        for name in ("Timeout", "ReadError", "ConnectError", "NetworkError", "RemoteProtocolError")
    ):
        return {"kind": "upstream_transport", "recoverable": True, "message": result["error"]}
    return {
        "kind": "schema_or_unclassified_failure",
        "recoverable": False,
        "message": result.get("parse_error", "No verified transient transport cause"),
    }


def transition(result, streaks, window, paused, epoch, last_reopened=0):
    streaks, window, paused = copy.deepcopy((streaks, window, paused))
    if (
        result.get("physical") is False
        or result.get("reused_from")
        or not {"logical", "slot", "kind"} <= result.keys()
    ):
        return streaks, window, paused
    route = str(result["slot"]) + "::" + result["kind"]
    failed = result.get("status") == "ambiguous" or (
        result.get("status") == "failed" and result.get("attempt", 0) >= 2
    )
    window.setdefault("last_failure_at", {})
    if last_reopened > window["last_failure_at"].get(route, 0):
        streaks[route] = 0
    streaks[route] = streaks.get(route, 0) + 1 if failed else 0
    if failed:
        window["last_failure_at"][route] = epoch
    window.setdefault("events", {})
    window.setdefault("seen", [])
    identity = result["logical"] + "::" + str(result.get("attempt", 1))
    fresh_ambiguous = result.get("status") == "ambiguous" and identity not in window["seen"]
    if fresh_ambiguous:
        window["seen"].append(identity)
        window["events"].setdefault(route, []).append({"identity": identity, "time": epoch})
    recent = [
        e for e in window["events"].get(route, []) if e["time"] > max(epoch - 1800, last_reopened)
    ]
    # A success never creates/rewrites a pause; subsequent failures cannot erase its cause.
    if not failed or route in paused:
        return streaks, window, paused
    if streaks[route] >= 2 or (fresh_ambiguous and len(recent) >= 2):
        cause = failure_cause(result)
        paused[route] = {
            "at": datetime.fromtimestamp(epoch, UTC).isoformat(),
            "reason": "Repeated exhausted failure / bounded ambiguous receipt circuit",
            "cause": {
                **cause,
                "logical": result["logical"],
                "attempt": result.get("attempt"),
                "generation_id": result.get("generation_id"),
                "http_status": result.get("http_status"),
            },
            "recoverable": cause["recoverable"],
            "retry_not_before": epoch + 300,
        }
    return streaks, window, paused


def cooldown_recoveries(paused, histories, checks_pass, epoch):
    remaining, histories = copy.deepcopy((paused, histories))
    opened = []
    if not checks_pass:
        return remaining, histories, opened
    for route, entry in list(remaining.items()):
        recent = [t for t in histories.get(route, []) if epoch - t < 3600]
        if (
            entry.get("recoverable")
            and entry.get("retry_not_before", float("inf")) <= epoch
            and len(recent) < 2
        ):
            histories[route] = [*recent, epoch]
            opened.append((route, entry))
            remaining.pop(route)
    return remaining, histories, opened
