"""Read-only/offline regression fixtures for operational recovery only."""

import copy
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from circuits import cooldown_recoveries, failure_cause, provider_fault, transition


def result(status="complete", logical="x", attempt=1, **kw):
    return dict(
        logical=logical,
        slot=4,
        kind="full",
        physical=True,
        status=status,
        attempt=attempt,
        http_status=200,
        finish_reason="stop",
        **kw,
    )


def test_success_cannot_rewrite_pause_from_old_ambiguities():
    pause = {
        "4::full": {
            "at": "old",
            "recoverable": True,
            "retry_not_before": 300,
            "cause": {"kind": "upstream_transport"},
        }
    }
    window = {
        "events": {"4::full": [{"identity": "a", "time": 10}, {"identity": "b", "time": 20}]},
        "seen": ["a", "b"],
    }
    original = copy.deepcopy(pause)
    _, _, new = transition(result(), {"4::full": 2}, window, pause, 100)
    assert new == original
    assert pause == original
    _, _, new = transition(result(), {}, window, {}, 100)
    assert new == {}


def test_later_failure_cannot_change_original_cause_or_extend_cooldown():
    pause = {
        "4::full": {
            "at": "old",
            "recoverable": True,
            "retry_not_before": 300,
            "cause": {"logical": "first"},
        }
    }
    _, _, new = transition(
        result("failed", attempt=2, parse_error="bad JSON"),
        {"4::full": 2},
        {"events": {}, "seen": []},
        pause,
        200,
    )
    assert new == pause


def test_nested_upstream_interrupt_not_genuine_schema_failure():
    native = {
        "choices": [
            {
                "finish_reason": "error",
                "error": {"code": 502, "message": "stream interrupted"},
                "message": {"content": '{"partial'},
            }
        ]
    }
    fault = provider_fault(native, 200)
    assert fault["recoverable"]
    r = result(
        "failed", attempt=2, parse_error="Unterminated JSON", raw_response=json.dumps(native)
    )
    assert failure_cause(r)["kind"] == "upstream_transport"
    _, _, pause = transition(r, {"4::full": 1}, {"events": {}, "seen": []}, {}, 100)
    assert pause["4::full"]["recoverable"]


def test_real_schema_failure_is_not_automatically_reopened():
    r = result("failed", attempt=2, parse_error="missing required fields")
    _, _, pause = transition(r, {"4::full": 1}, {"events": {}, "seen": []}, {}, 100)
    assert not pause["4::full"]["recoverable"]
    remaining, _, opened = cooldown_recoveries(pause, {}, True, 1000)
    assert remaining == pause
    assert opened == []


def test_cooldown_requires_elapsed_time_and_successful_checks():
    p = {
        "4::full": {"recoverable": True, "retry_not_before": 400, "cause": {"logical": "unchanged"}}
    }
    assert not cooldown_recoveries(p, {}, True, 399)[2]
    assert not cooldown_recoveries(p, {}, False, 500)[2]
    remaining, h, opened = cooldown_recoveries(p, {}, True, 500)
    assert remaining == {}
    assert h["4::full"] == [500]
    assert opened[0][1] == p["4::full"]
    assert p["4::full"]["cause"]["logical"] == "unchanged"


def test_cooldown_keeps_bounded_reopens_and_unrelated_manual_pause():
    p = {"4::full": {"recoverable": True, "retry_not_before": 1}, "human": {"recoverable": False}}
    remaining, _, opened = cooldown_recoveries(p, {"4::full": [100, 200]}, True, 300)
    assert remaining == p
    assert not opened


def test_after_reopen_old_ambiguities_cannot_retrigger_on_success():
    w = {
        "events": {"4::full": [{"identity": "a", "time": 10}, {"identity": "b", "time": 20}]},
        "seen": ["a", "b"],
    }
    _, _, p = transition(result(), {}, w, {}, 400, last_reopened=300)
    assert not p
    _, _, p = transition(result("ambiguous", logical="new"), {}, w, {}, 400, last_reopened=300)
    assert not p


def test_unknown_charge_never_makes_new_retry_authority():
    r = result("ambiguous", raw_response=json.dumps({"error": {"code": 504, "message": "timeout"}}))
    assert failure_cause(r)["recoverable"]
    assert "retryable" not in r


def test_reopened_circuit_does_not_inherit_old_failure_streak():
    w = {"events": {}, "seen": [], "last_failure_at": {"4::full": 100}}
    r = result("failed", attempt=2, raw_response=json.dumps({"error": {"code": 502}}))
    s, w, p = transition(r, {"4::full": 2}, w, {}, 400, last_reopened=300)
    assert s["4::full"] == 1
    assert not p
    s, w, p = transition({**r, "logical": "second"}, s, w, p, 401, last_reopened=300)
    assert p["4::full"]["recoverable"]
