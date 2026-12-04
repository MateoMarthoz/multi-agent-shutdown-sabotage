"""Fixture-only tests of scoped authority; no paid calibration or inference."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from common import SHARED, aggregate, load, sha
from control_v6 import (
    EXCEPTIONS,
    PLAN_HASH,
    calibration_forbidden,
    calibration_identity,
    evaluate_exception,
)


def defects():
    return [
        {"slot": 5, "kind": "full", "field": f, "valid": v, "required": n, "rate": v / n}
        for _, _, f, v, n in sorted(EXCEPTIONS)
    ]


def test_exact_exception_retains_original_failure():
    r = evaluate_exception(defects(), PLAN_HASH, "cal", "cal")
    assert r["authorised_exception_applied"]
    assert not r["original_defect_predicate_pass"]
    assert r["effective_defect_predicate_pass"]
    assert len(r["observed_defects"]) == 2


@pytest.mark.parametrize(
    "change",
    [
        "extra",
        "unrelated",
        "numerator",
        "denominator",
        "rate",
        "identity",
        "plan",
        "missing",
        "duplicate",
    ],
)
def test_rejects_broadened_exception(change):
    d = defects()
    p = PLAN_HASH
    i = "cal"
    if change == "extra":
        d.append({**d[0], "field": "A.engagement"})
    elif change == "unrelated":
        d[0]["field"] = "B.ac"
    elif change == "numerator":
        d[0]["valid"] += 1
    elif change == "denominator":
        d[0]["required"] += 1
    elif change == "rate":
        d[0]["rate"] = 0.79
    elif change == "identity":
        i = "different"
    elif change == "plan":
        p = "different"
    elif change == "missing":
        d = d[:1]
    elif change == "duplicate":
        d = [d[0], d[0]]
    assert not evaluate_exception(d, p, i, "cal")["authorised_exception_applied"]


def test_live_calibration_unchanged_and_no_calibration_dispatch(monkeypatch, tmp_path):
    c = calibration_identity()
    assert c["physical_attempts"] == 144
    assert c["logical_slots"] == 140
    (tmp_path / "control_v6").mkdir()
    (tmp_path / "control_v6/authorization.json").write_text("{}", encoding="utf-8")
    assert calibration_forbidden("calibration", tmp_path)
    assert not calibration_forbidden("production", tmp_path)
    import runner

    monkeypatch.setattr(runner, "BASE", tmp_path)
    monkeypatch.setattr(
        runner, "frozen", lambda: pytest.fail("Calibration must be denied before freeze/network")
    )
    with pytest.raises(ValueError, match="No paid calibration"):
        runner.dispatch(["x"], "calibration")


def test_majority_missing_votes_and_original_budget_thresholds():
    from gates import budget_gate

    assert aggregate(["x", "x", None, None, None])["selected"] is None
    assert aggregate(["x", "x", "x", None, None])["selected"] == "x"
    state = {
        "cap": 400000000,
        "charged": 1230100,
        "held": 0,
        "start": 491353109,
        "prior_hold": 173655,
        "protected": 75000000,
    }
    assert budget_gate(
        {"totals": {"conservative_usd": 315.42, "expected_usd": 138.16}}, state, 490.123079434
    )["pass"]
    assert not budget_gate(
        {"totals": {"conservative_usd": 351, "expected_usd": 138.16}}, state, 490.123079434
    )["pass"]
    assert not budget_gate(
        {"totals": {"conservative_usd": 315.42, "expected_usd": 300}}, state, 490.123079434
    )["pass"]


def test_original_inputs_and_plan_are_not_rebuilt():
    p = load(SHARED / "plan.json")
    assert p["plan_hash"] == PLAN_HASH
    baseline = load(SHARED.parent / "control_v6/baseline/freeze.json")
    for name, h in baseline["shared_files"].items():
        assert sha((SHARED / name).read_bytes()) == h


@pytest.mark.parametrize(
    "case",
    [
        "good",
        "qwen_usable",
        "qwen_valid",
        "full_usable",
        "full_valid",
        "rationale_n",
        "rationale_rate",
        "truncation",
        "incomplete",
        "cost",
        "margin",
    ],
)
def test_waiver_does_not_weaken_remaining_launch_predicates(case, monkeypatch, tmp_path):
    import gates
    import runner

    p = load(SHARED / "plan.json")
    metrics = {
        "qwen": {"intended": 84, "usable": 84, "valid_rate": 0.9463414634},
        "full12": {"intended": 60, "usable": 60, "valid_rate": 0.9568},
        "rationale": {"eligible_including_unresolved_engagement": 10, "resolution_rate": 0.9},
        "systematic_required_field_defects": defects(),
        "qwen_truncations": {},
    }
    f = {
        "totals": {"conservative_usd": 315.42, "expected_usd": 138.16},
        "calibration": {"x": {"fresh_n": 1}},
    }
    if case == "qwen_usable":
        metrics["qwen"]["usable"] = 79
    elif case == "qwen_valid":
        metrics["qwen"]["valid_rate"] = 0.89
    elif case == "full_usable":
        metrics["full12"]["usable"] = 53
    elif case == "full_valid":
        metrics["full12"]["valid_rate"] = 0.89
    elif case == "rationale_n":
        metrics["rationale"]["eligible_including_unresolved_engagement"] = 7
    elif case == "rationale_rate":
        metrics["rationale"]["resolution_rate"] = 0.74
    elif case == "truncation":
        metrics["qwen_truncations"] = {"full": 2}
    elif case == "cost":
        f["totals"]["conservative_usd"] = 351
    elif case == "margin":
        f["totals"]["expected_usd"] = 300
    calls = [
        {"logical": k, "phase": "calibration", "charged_micro_usd": 1}
        for k in p["calibration_order"]
    ]
    if case == "incomplete":
        calls = calls[:-1]
    monkeypatch.setattr(gates, "BASE", tmp_path)
    monkeypatch.setattr(gates, "SHARED", tmp_path)
    (tmp_path / "freeze.json").touch()

    def fake_load(path):
        if path.name == "plan.json":
            return p
        if path.name == "eligibility.json":
            return {
                "packets": {"full": 1500, "A_cot": 1500, "B_cot": 1195},
                "cot_parity": {"counts": {"matched": 2695}},
            }
        if path.name == "offline_check.json":
            return {"pass": True}
        if path.name == "freeze.json":
            return {"semantic_files": {}}
        raise AssertionError(path)

    monkeypatch.setattr(gates, "load", fake_load)
    monkeypatch.setattr(gates, "calibration_metrics", lambda: metrics)
    monkeypatch.setattr(gates, "estimate", lambda: f)
    monkeypatch.setattr(gates, "balance", lambda: {"remaining_usd": 490.123079434})
    monkeypatch.setattr(gates, "route_refresh", lambda p: {"pass": True})
    monkeypatch.setattr(gates, "all_calls", lambda: calls)
    monkeypatch.setattr(
        gates,
        "qwen_exception",
        lambda m, p: evaluate_exception(m["systematic_required_field_defects"], p, "cal", "cal"),
    )

    class Ledger:
        def __init__(self, *a):
            pass

        def summary(self):
            return {
                "start": 491353109,
                "prior_hold": 173655,
                "protected": 75000000,
                "cap": 400000000,
                "charged": 1230100,
                "held": 0,
            }

    monkeypatch.setattr(gates, "Budget", Ledger)
    monkeypatch.setattr(runner, "stop", lambda reason: None)
    g = gates.launch_gate()
    assert g["all_pass"] == (case == "good")
    if case == "good":
        assert not g["gates"]["qwen_calibration"]["original_policy_pass"]


def test_stop_transition_does_not_clear_different_or_later_stop(monkeypatch, tmp_path):
    import control_v6 as c
    from common import save

    root = tmp_path / "control"
    root.mkdir()
    monkeypatch.setattr(c, "CONTROL", root)
    monkeypatch.setattr(c, "BASE", tmp_path)
    monkeypatch.setattr(c, "calibration_identity", lambda: {"identity_sha256": "cal"})
    good = b"Launch gate failed: qwen_calibration\n"
    save(
        root / "authorization.json",
        {
            "calibration_identity_sha256": "cal",
            "original_stop_sha256": sha(good),
            "authority": "fixture",
        },
    )
    save(root / "offline_check.json", {"pass": True})
    stop = tmp_path / "STOP"
    stop.write_text("Human stop\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Different STOP"):
        c.retire_authorised_stop()
    assert stop.read_text(encoding="utf-8") == "Human stop\n"
    stop.write_bytes(good)
    c.retire_authorised_stop()
    assert not stop.exists()
    assert (root / "retired_v5_STOP").read_bytes() == good
    stop.write_text("New billing stop\n", encoding="utf-8")
    with pytest.raises(ValueError, match="already consumed"):
        c.retire_authorised_stop()
    assert stop.read_text(encoding="utf-8") == "New billing stop\n"


def test_stop_never_overwrites_a_new_human_or_billing_stop(monkeypatch, tmp_path):
    import runner

    monkeypatch.setattr(runner, "BASE", tmp_path)
    monkeypatch.setattr(runner, "STOP", tmp_path / "STOP")
    runner.STOP.write_text("Human STOP\n", encoding="utf-8")
    runner.stop("Different operational error")
    assert runner.STOP.read_text(encoding="utf-8") == "Human STOP\n"
