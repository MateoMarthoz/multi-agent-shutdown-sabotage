"""Offline admission regression checks; no gateway calls."""

import ast
from copy import deepcopy

from recovery_pass import eligible, receipt_settled, scoped_attempt


def fixture():
    return (
        [
            {
                "attempt": 2,
                "judge": 2,
                "status": "failed",
                "retryable": True,
                "parse_error": "invalid JSON",
                "fingerprint": "same",
                "raw_response": '{"usage":{"cost":0.001}}',
            }
        ],
        [
            {"attempt": 1, "status": "failed", "charged": 1000, "fingerprint": "same"},
            {"attempt": 2, "status": "failed", "charged": 1000, "fingerprint": "same"},
        ],
    )


def test_settled_api_failure_allowed():
    rows, attempts = fixture()
    assert eligible(rows, attempts)
    assert receipt_settled(rows[0], attempts[0])


def test_ambiguous_inflight_refused_completed_and_third_attempt_excluded():
    rows, attempts = fixture()
    for status in ("ambiguous", "reserved", "refused", "complete"):
        altered = deepcopy(attempts)
        altered[0]["status"] = status
        assert not eligible(rows, altered)
    attempts[0]["charged"] = None
    assert not eligible(rows, attempts)
    rows, attempts = fixture()
    assert not eligible(rows, [*attempts, attempts[0]])


def test_mistral_and_parsed_evidence_failures_and_disagreement_excluded():
    rows, attempts = fixture()
    rows[0]["judge"] = 4
    assert not eligible(rows, attempts)
    rows[0]["judge"] = 2
    rows[0]["parseable"] = True
    assert not eligible(rows, attempts)
    rows[0]["parseable"] = False
    rows[0]["valid_fields"] = 1
    assert not eligible(rows, attempts)


def test_authoritative_receipts_and_zero_charge_basis():
    rows, attempts = fixture()
    rows[0]["raw_response"] = '{"error":"unavailable"}'
    assert not receipt_settled(rows[0], attempts[0])
    rows[0].update(http_status=429, zero_charge_basis="Verified gateway contract")
    attempts[0]["charged"] = 0
    assert receipt_settled(rows[0], attempts[0])
    attempts[0]["fingerprint"] = "changed"
    assert not receipt_settled(rows[0], attempts[0])


def test_transport_adapter_changes_only_the_attempt_admission_constant():
    function, original, adapted = scoped_attempt()
    tree = ast.parse(adapted)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Compare)
            and ast.dump(node.left) == ast.dump(ast.parse("len(prior)", mode="eval").body)
            and len(node.comparators) == 1
        ):
            node.comparators[0].value = 2
    assert ast.dump(tree) == ast.dump(ast.parse(original))
    assert function.__globals__["STOP"] is not None
    assert function.__globals__["body_for_slot"] is not None
