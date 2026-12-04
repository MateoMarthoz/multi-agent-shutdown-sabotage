"""Offline authentication and scheduling regressions; no paid calls."""

import base64
import hashlib
import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
import bootstrap  # noqa: F401
from auth_control import HawkAuth
from scheduling import admissible, next_index


def token(exp, n=0):
    return (
        "x."
        + base64.urlsafe_b64encode(json.dumps({"exp": exp, "n": n}).encode()).decode().rstrip("=")
        + ".x"
    )


def response(code, data):
    return httpx.Response(code, json=data, request=httpx.Request("GET", "https://example.test"))


def test_issued_token_expiry_not_fresh_fixed_cache():
    clock = [100.0]
    tokens = iter([token(200), token(1000, 1)])
    fetched = []

    def fetch():
        v = next(tokens)
        fetched.append(v)
        return v

    def get(url, **kwargs):
        return response(200, {"sub": "same"})

    auth = HawkAuth(hashlib.sha256(b"same").hexdigest(), get, fetch, lambda: clock[0])
    first = auth.headers()
    assert auth.deadline == 140
    clock[0] = 141
    assert auth.headers() != first
    assert len(fetched) == 2


def test_balance_401_one_refresh_and_verified_same_account():
    statuses = iter([401, 200])
    accounts = []
    tokens = iter([token(1000), token(1000, 1)])

    def get(url, **kwargs):
        if url.endswith("/auth/me"):
            accounts.append(1)
            return response(200, {"sub": "same"})
        return response(next(statuses), {"status": "available", "remaining_usd": 400})

    auth = HawkAuth(hashlib.sha256(b"same").hexdigest(), get, lambda: next(tokens), lambda: 100)
    assert auth.balance()["remaining_usd"] == 400
    assert len(accounts) == 2


def test_balance_reauthentication_is_bounded():
    n = []

    def get(url, **kwargs):
        if url.endswith("/auth/me"):
            return response(200, {"sub": "same"})
        n.append(1)
        return response(401, {})

    auth = HawkAuth(hashlib.sha256(b"same").hexdigest(), get, lambda: token(1000), lambda: 100)
    with pytest.raises(httpx.HTTPStatusError):
        auth.balance()
    assert len(n) == 2


def test_account_change_fails_closed():
    auth = HawkAuth(
        "wrong",
        lambda *a, **k: response(200, {"sub": "different"}),
        lambda: token(1000),
        lambda: 100,
    )
    with pytest.raises(ValueError, match="identity changed"):
        auth.headers()


def test_expired_cli_token_never_authorises_network():
    def get(*a, **k):
        raise AssertionError("No network for expired token")

    auth = HawkAuth("x", get, lambda: token(99), lambda: 100)
    with pytest.raises(ValueError, match="expired"):
        auth.headers()


def test_stale_concurrent_401_cannot_evict_fresh_token():
    auth = HawkAuth("x")
    auth.token = "fresh"
    auth.deadline = 1000
    auth.invalidate({"Authorization": "Bearer old"})
    assert auth.token == "fresh"


def test_slow_route_cannot_block_unrelated_admission():
    active = [{"judge": 4, "kind": "full", "reserved": 100}] * 32
    queue = [
        {"judge": 4, "kind": "full", "reserved": 100},
        {"judge": 1, "kind": "full", "reserved": 100},
    ]
    assert next_index(queue, active, {}, 0, 0) == 1
    assert not admissible(queue[0], active)


def test_reservations_route_pause_and_global_bound():
    r = {"judge": 1, "kind": "full", "reserved": 100}
    assert next_index([r], [], {}, 4_999_950, 0) is None
    assert next_index([r], [], {"1::full": {}}, 0, 0) is None
    assert not admissible(r, [{"judge": 2, "kind": "A_cot"}] * 100)


def test_production_only_forbids_all_calibration(tmp_path):
    from transport import calibration_forbidden

    p = tmp_path / "control/authentication_resume"
    p.mkdir(parents=True)
    (p / "production_only.json").write_text("{}")
    assert calibration_forbidden("calibration", tmp_path)
    assert not calibration_forbidden("production", tmp_path)


@pytest.mark.parametrize("physical", [False, True])
def test_orphan_before_vs_after_dispatch_never_resends(tmp_path, monkeypatch, physical):
    import persistent
    import planning
    import transport
    from accounting import CumulativeBudget

    authority = tmp_path / "budget.sqlite3"
    budget = CumulativeBudget(authority)
    budget.initialize(490_000_000, 173655)
    key = "v9::new::original::fixture::full::1"
    attempt = budget.reserve(key, "production", "fp", 100000, 490_000_000)
    if physical:
        budget.dispatched(key, attempt)
    monkeypatch.setattr(persistent, "AUTHORITY", authority)
    monkeypatch.setattr(persistent, "OUT", tmp_path)
    monkeypatch.setattr(
        planning, "slot", lambda k: {"logical": k, "judge": 1, "episode": "fixture", "kind": "full"}
    )
    monkeypatch.setattr(transport, "append", lambda path, row: None)
    persistent.reconcile_orphans()
    summary = budget.summary()
    assert summary["held"] == (100000 if physical else 0)
    with budget.connect() as c:
        state = c.execute("select status from attempts").fetchone()[0]
    assert state == ("ambiguous" if physical else "cancelled")
    if physical:
        with pytest.raises(ValueError, match="Held"):
            budget.reserve(key, "production", "fp", 100000, 490_000_000)


def test_v9_controller_cannot_import_legacy_calibration_workflow():
    from bootstrap import CODE
    from control_workflow import execute

    assert Path(execute.__code__.co_filename).resolve() == (CODE / "workflow.py").resolve()


def test_submitted_unreserved_workers_and_safe_retry_capacity():
    from scheduling import unreserved_ceiling

    row = {"logical": "x", "reserved": 100}
    assert unreserved_ceiling([row], lambda _: []) == 100
    assert unreserved_ceiling([row], lambda _: [(1, "failed", 10)]) == 100
    assert unreserved_ceiling([row], lambda _: [(1, "reserved", None)]) == 0
    assert unreserved_ceiling([row], lambda _: [(1, "ambiguous", None)]) == 0
    assert unreserved_ceiling([row], lambda _: [(1, "complete", 10)]) == 0


def test_balance_singleflight_cache_and_forced_live_refresh():
    clock = [100.0]
    count = []

    def get(url, **kwargs):
        if url.endswith("/auth/me"):
            return response(200, {"sub": "same"})
        count.append(1)
        return response(200, {"status": "available", "remaining_usd": 400})

    auth = HawkAuth(hashlib.sha256(b"same").hexdigest(), get, lambda: token(1000), lambda: clock[0])
    auth.balance()
    clock[0] = 102
    auth.balance()
    assert len(count) == 1
    auth.balance(force=True)
    assert len(count) == 2
    clock[0] = 108
    auth.balance()
    assert len(count) == 3


def test_deadline_is_gmt_and_has_export_buffer():
    from datetime import UTC, datetime

    from runtime_ops import CUTOFF, DEADLINE, HARD_EXPORT, TARGET

    assert datetime.fromtimestamp(DEADLINE, UTC).isoformat() == "2026-12-03T08:00:00+00:00"
    assert TARGET < CUTOFF < HARD_EXPORT < DEADLINE
    assert DEADLINE - HARD_EXPORT == 600


def test_operational_ramp_is_bounded_without_changing_requests(tmp_path, monkeypatch):
    import runtime_ops

    monkeypatch.setattr(runtime_ops, "OUT", tmp_path)
    (tmp_path / "control/authentication_resume").mkdir(parents=True)
    r = runtime_ops.adapt(
        {"elapsed_seconds": 180, "physical_completions_per_minute": 20, "routes": []}
    )
    assert r["global"] == 75
    assert r["mistral_full"] == 20
    for _ in range(5):
        r = runtime_ops.adapt(
            {"elapsed_seconds": 180, "physical_completions_per_minute": 20, "routes": []}
        )
    assert r["global"] == 100
    assert r["mistral_full"] == 32
    assert r["judges"]["4"] == 48
