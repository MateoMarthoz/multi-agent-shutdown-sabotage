"""Exercise audit recovery against Inspect's native archive writer and reader."""

import json
from pathlib import Path

import pytest
from inspect_ai import Task
from inspect_ai import eval as inspect_eval
from inspect_ai.log import read_eval_log
from inspect_ai.model import ModelOutput, get_model
from inspect_ai.solver import Generate, TaskState, chain, solver

from multi_agent_shutdown_sabotage import audit, multi_agent_shutdown_sabotage


def test_native_batch_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    actor = "mockllm/native-batch"
    folder = tmp_path / "collection"
    spec = {"actor": actor, "condition": "bare-agent"}
    started: list[int] = []
    actor_calls: list[int] = []
    active_episode = 0
    fail = True

    @solver
    def interrupt_second_episode():
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            nonlocal active_episode
            active_episode = state.metadata["episode"]
            started.append(active_episode)
            if fail and active_episode == 1:
                raise RuntimeError("injected interruption after first sample")
            return state

        return solve

    def complete(*args):
        actor_calls.append(active_episode)
        return ModelOutput.for_tool_call(actor, "end_session", {})

    def native_eval(task: Task, *, model, model_roles, log_dir):
        assert model == actor
        return inspect_eval(
            task,
            model=get_model(actor, custom_outputs=complete),
            model_roles={"grader": "mockllm/grader"},
            solver=chain(interrupt_second_episode(), task.solver),
            log_dir=log_dir,
            max_samples=1,
            fail_on_error=True,
            display="none",
        )

    monkeypatch.setattr(audit, "eval", native_eval)

    def collect() -> None:
        task = multi_agent_shutdown_sabotage(
            n=3, shadow_continue=True, judges=False, corrections=False
        )
        audit.run_batches(folder, spec, task, "mock", batch_size=2, resume=True)

    with pytest.raises(RuntimeError, match="Incomplete batch attempt"):
        collect()
    (first,) = folder.rglob("*.eval")
    initial = first.read_bytes()
    partial = read_eval_log(str(first))
    assert partial.status == "error"
    assert partial.samples
    assert [s.metadata["episode"] for s in partial.samples if not s.error and s.scores] == [0]
    assert started == [0, 1]
    assert actor_calls == [0]

    manifest = first.parent / "manifest.json"
    sealed = manifest.read_text(encoding="utf-8")
    running = json.loads(sealed)
    running["status"] = "running"
    del running["logs"]
    audit.write_manifest(manifest, running)
    first.write_bytes(b"interrupted zip")
    fail = False
    with pytest.raises(ValueError, match="Cannot verify batch archive"):
        collect()
    assert actor_calls == [0]
    assert first.read_bytes() == b"interrupted zip"
    first.write_bytes(initial)

    collect()
    assert started == [0, 1, 1, 2]
    assert actor_calls == [0, 1, 2]
    assert first.read_bytes() == initial
    logs = [read_eval_log(str(path)) for path in folder.rglob("*.eval")]
    successes = [s for log in logs for s in log.samples or [] if s.scores and not s.error]
    assert sorted(s.metadata["episode"] for s in successes) == [0, 1, 2]
    samples = [s for log in logs for s in log.samples or []]
    assert len({s.id for s in samples}) == len(samples)
    collect()
    assert actor_calls == [0, 1, 2]

    recovered = json.loads(manifest.read_text(encoding="utf-8"))
    assert recovered["status"] == "incomplete"
    assert recovered["logs"][first.name] == audit.fingerprint(first)
    first.write_bytes(initial + b"tampered")
    with pytest.raises(ValueError, match="checksums"):
        collect()
    assert actor_calls == [0, 1, 2]
    first.write_bytes(initial)
