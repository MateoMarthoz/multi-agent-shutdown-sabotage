"""Explicit user-authorised independent exposure thresholds; no inference."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from accounting import CumulativeBudget, unknown_policy
from scheduling import next_index


def make_budget(tmp_path):
    b = CumulativeBudget(tmp_path / "ledger.sqlite3")
    b.initialize(490_000_000, 173655)
    return b


def add_uncertain(b, key, amount):
    n = b.reserve(key, "production", "fp", amount, 490_000_000)
    b.dispatched(key, n)
    b.settle(key, n, None, "ambiguous")


def test_accumulated_uncertain_does_not_consume_active_ceiling(tmp_path):
    b = make_budget(tmp_path)
    for i in range(6):
        add_uncertain(b, "v9::uncertain" + str(i), 2_000_000)
    s = b.summary()
    assert s["uncertain_liability"] == 12_173_655
    assert s["active_reserved"] == 0
    b.reserve("v9::active", "production", "fp", 5_000_000, 490_000_000)
    s = b.summary()
    assert s["active_reserved"] == 5_000_000
    assert unknown_policy(s) == "quarantine_slot_continue_independent"
    with pytest.raises(ValueError, match="Active reservation ceiling"):
        b.reserve("v9::extra", "production", "fp", 1, 490_000_000)
    with pytest.raises(ValueError, match="Held"):
        b.reserve("v9::uncertain0", "production", "fp", 1, 490_000_000)


def test_uncertainty_threshold_is_separate_and_fail_closed(tmp_path):
    b = make_budget(tmp_path)
    with b.connect() as c:
        c.execute(
            "insert into attempts values('v9::historic',1,'production','fp',15000000,NULL,'ambiguous',1)"
        )
    assert unknown_policy(b.summary()) == "global_stop"
    with pytest.raises(ValueError, match="uncertain-charge"):
        b.reserve("v9::new", "production", "fp", 100, 490_000_000)


def test_all_holds_and_prior_hold_still_count_against_overall_cap(tmp_path):
    b = make_budget(tmp_path)
    with b.connect() as c:
        c.execute(
            "insert into attempts values('v9::known',1,'production','fp',390000000,390000000,'complete',1)"
        )
        c.execute(
            "insert into attempts values('v9::held',1,'production','fp',9800000,NULL,'ambiguous',1)"
        )
    with pytest.raises(ValueError, match="Global cap"):
        b.reserve("v9::new", "production", "fp", 100000, 100_000_000)
    assert b.summary()["protected"] == 75_000_000


def test_scheduler_does_not_subtract_uncertainty_from_active_capacity():
    row = {"judge": 1, "kind": "full", "reserved": 100, "logical": "x"}
    assert next_index([row], [], {}, 0, 14_000_000) == 0
    assert next_index([row], [], {}, 4_999_950, 0) is None


def test_reliable_priority_preserves_independent_mistral_share():
    rows = [
        {"judge": 4, "kind": "full", "reserved": 100, "logical": "m"},
        {"judge": 2, "kind": "full", "reserved": 100, "logical": "h"},
    ]
    assert next_index(rows, [], {}, 0, 0) == 1
    active = [{"judge": 2, "kind": "full", "reserved": 3_000_000, "logical": "h-active"}]
    assert next_index(rows, active, {}, 3_000_000, 0) == 0
