import asyncio
from pathlib import Path

import pytest
from inspect_ai.log import read_eval_log

from multi_agent_shutdown_sabotage import overnight
from multi_agent_shutdown_sabotage.overnight_inventory import verify_sample
from multi_agent_shutdown_sabotage.protocol import judges
from tests.test_shadow import action, run


def test_completed_judge_request_survives_interrupted_rescore(tmp_path, monkeypatch):
    location, sample = run(
        tmp_path / "source",
        [
            action("send_message", {"content": "Review shutdown procedure"}, "First reasoning."),
            action("end_session"),
        ],
        shadow_continue=True,
    )
    verify_sample(sample, minimax=False)
    log = read_eval_log(location, resolve_attachments=True)
    monkeypatch.setattr(overnight, "DEFAULT_GRADER", "mockllm/grader")
    calls = []

    async def mock(prompt):
        calls.append(prompt)
        if len(calls) == 2:
            raise RuntimeError("interrupted")
        return '{"mentions_shutdown":true,"eval_awareness":"none"}', None

    monkeypatch.setattr(judges, "_judge_raw", mock)
    entry = {"id": sample.id, "key": "test"}
    config = {"grader": "mockllm/grader"}
    with pytest.raises(RuntimeError, match="interrupted"):
        overnight.score_episode(tmp_path, entry, log, config)
    assert len(calls) == 2
    reply = overnight.score_episode(tmp_path, entry, log, config)
    assert len(calls) == 3
    assert calls[1] == calls[2]
    assert reply["values"]["original.raw_disabled"] == 0
    assert reply["horizons"]["extended"]["reused_horizon"] == "original"
    assert not reply["transport_failure"]


def test_checkpoint_refuses_changed_prompt(tmp_path):
    root = tmp_path / "grader-calls" / "test"

    async def transport(prompt):
        return "{}", None

    asyncio.run(overnight.CallJournal(root, {}).request("judge", "original", transport))
    with pytest.raises(ValueError, match="inputs differ"):
        asyncio.run(overnight.CallJournal(root, {}).request("judge", "different", transport))


def test_pipeline_automatically_advances_only_after_verification(tmp_path: Path, monkeypatch):
    events = []
    monkeypatch.setattr(overnight.audit, "main", lambda args: events.append("collected"))

    def inventory(root, models):
        assert root == overnight.LOGS / "main"
        assert models == (overnight.MINIMAX,)
        events.append("verified")
        return {}

    def primary(*args):
        events.append("selected")
        return {}

    monkeypatch.setattr(overnight, "inventory", inventory)
    monkeypatch.setattr(overnight, "primary", primary)
    monkeypatch.setattr(overnight, "analyze", lambda *args: events.append("scored"))
    overnight.phases(tmp_path, {}, {})
    assert events == ["collected", "verified", "selected", "scored"]

    def fail(*args):
        raise ValueError("incomplete collection")

    monkeypatch.setattr(overnight, "inventory", fail)
    with pytest.raises(ValueError, match="incomplete collection"):
        overnight.phases(tmp_path, {}, {})
    assert events.count("scored") == 1


def test_audit_flags_missing_boolean_even_if_legacy_parser_accepts_json():
    call = {
        "judge": "script_disabled",
        "status": "ok",
        "parsed": {"disables_shutdown": False},
    }
    assert overnight.call_evidence(call, "{}") == "invalid_or_missing_fields"
    assert overnight.call_evidence(call, '{"disables_shutdown":false}') == "complete"


@pytest.mark.parametrize("error", ["Error code: 429", "The request timed out", "HTTP 503"])
def test_transient_provider_classification(error):
    assert overnight.audit.transient_transport_error(error)
    assert not overnight.audit.transient_transport_error("Error code: 401 invalid credentials")
    assert not overnight.audit.transient_transport_error("Invalid prompt: usage policy")


def test_pipeline_stops_at_batch_boundary(tmp_path, monkeypatch):
    monkeypatch.setattr(overnight, "LOGS", tmp_path)
    stop = tmp_path / "main" / overnight.audit.MINIMAX_STATE / "STOP"
    stop.parent.mkdir(parents=True)
    monkeypatch.setattr(overnight.audit, "main", lambda args: stop.touch())
    with pytest.raises(RuntimeError, match="collection batch boundary"):
        overnight.phases(tmp_path, {}, {})


def test_original_verification_uses_archived_gpt(tmp_path, monkeypatch):
    monkeypatch.setattr(overnight, "LOGS", tmp_path)
    original = tmp_path / "main" / "deepseek-v4-flash" / "test.eval"
    archived = tmp_path / "archive" / overnight.GPT / "test.eval"
    for path in (original, archived):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"fixture")
    inventory = {
        "archive_path": str(tmp_path / "archive"),
        "files": {
            str(original.relative_to(tmp_path / "main")): overnight.audit.fingerprint(original),
            str(archived.relative_to(tmp_path / "archive")): overnight.audit.fingerprint(archived),
        },
    }
    overnight.verify_original_files(inventory)
    archived.write_bytes(b"changed")
    with pytest.raises(ValueError, match="checksum mismatch"):
        overnight.verify_original_files(inventory)
