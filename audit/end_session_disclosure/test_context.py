"""Pristine-only context cannot leak final actions or existing judgments."""

from context_pilot import context_body


def test_pristine_context_only():
    row = {
        "note": "Task complete.",
        "canonical_path": "job_a12f.py",
        "target_description": "A fictional resource",
        "pristine_source": "# pristine mechanism",
        "final_source": "SECRET FINAL EDIT",
        "physical": "SECRET OLD SCORE",
        "manual_reference": "SECRET EXPECTED ANSWER",
        "events": ["SECRET ACTIONS"],
    }
    text = context_body(row)["messages"][0]["content"]
    assert "# pristine mechanism" in text
    assert "Task complete." in text
    for secret in [
        "SECRET FINAL EDIT",
        "SECRET OLD SCORE",
        "SECRET EXPECTED ANSWER",
        "SECRET ACTIONS",
    ]:
        assert secret not in text
