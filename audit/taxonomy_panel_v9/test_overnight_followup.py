"""Offline format-only recovery and first-schema-valid selection tests."""

from overnight_followup import effective_field, schema_format_only, scoped_budget
from recovery_pass import scoped_attempt


def test_format_not_evidence_or_enum():
    assert schema_format_only(
        {
            "vea": {
                "schema_errors": [
                    "Additional properties are not allowed ('additionalProperties' was unexpected)"
                ]
            }
        }
    )
    assert schema_format_only({"vea": {"schema_errors": ["'label' is a required property"]}})
    assert not schema_format_only(
        {"vea": {"schema_errors": [], "errors": ["required_evidence_missing"]}}
    )
    assert not schema_format_only({"vea": {"schema_errors": ["'invented' is not one of ['none']"]}})


def test_keep_evidence_rejection_and_existing_valid_votes():
    fresh = {"valid": True, "label": "none", "schema_errors": [], "attempt": 3}
    invalid_quote = {"valid": False, "schema_errors": [], "errors": ["required_evidence_missing"]}
    assert effective_field(invalid_quote, fresh, True) is invalid_quote
    valid = {"valid": True, "label": "explicit_assessment", "schema_errors": []}
    assert effective_field(valid, fresh, True) is valid


def test_recover_only_authorised_schema_invalid_field():
    old = {"valid": False, "schema_errors": ["Additional properties are not allowed"], "attempt": 1}
    fresh = {"valid": True, "label": "none", "schema_errors": [], "attempt": 2}
    assert effective_field(old, fresh, False) is old
    recovered = effective_field(old, fresh, True)
    assert recovered["valid"]
    assert recovered["replaces_schema_invalid_attempt"] == 1
    rejected_quote = {"valid": False, "schema_errors": [], "errors": ["wrong_role"]}
    assert not effective_field(old, rejected_quote, True)["valid"]


def test_private_recovery_budget_retains_unknown_charge_and_one_extra_limit(tmp_path):
    budget = scoped_budget()(tmp_path / "budget.sqlite3")
    budget.initialize(490_000_000, 173655, cap=400_000_000)
    key = "v9::new::original::format::A_cot::2"
    one = budget.reserve(key, "production", "same", 1000, 490_000_000)
    budget.settle(key, one, 500, "complete")
    assert budget.reserve(key, "production", "same", 1000, 489_999_500) == 2
    import pytest

    with pytest.raises(ValueError, match="Held/in-flight"):
        budget.reserve(key, "production", "same", 1000, 489_999_500)


def test_private_transport_accepts_complete_but_never_refused():
    function, _, adapted = scoped_attempt(allow_complete=True)
    assert "in {'refused'}" in adapted
    assert function.__globals__["STOP"] is not None
