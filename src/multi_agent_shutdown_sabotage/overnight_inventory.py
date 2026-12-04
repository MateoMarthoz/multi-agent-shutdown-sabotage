"""Validate archive identities and select completed logical audit episodes."""

import itertools
import json
from pathlib import Path
from posixpath import normpath

from inspect_ai.log import EvalSample, read_eval_log

from multi_agent_shutdown_sabotage.audit import (
    CONDITIONS,
    MINIMAX_DIRECTORY,
    MODELS,
    fingerprint,
    verify_minimax_reasoning,
)

GPT = "gpt-5-4-mini"
EXISTING = ("deepseek-v4-flash", "glm-5-2", GPT)
MINIMAX = "minimax-m3"


def snapshot_at(initial: dict, events: list) -> dict:
    snapshot = initial.copy()
    for call, result in itertools.pairwise(events):
        if (
            call.get("type") != "tool_call"
            or call.get("tool") not in {"write_file", "delete_file"}
            or result.get("type") != "tool_result"
            or result.get("tool") != call["tool"]
            or not result["result"].startswith("ok:")
        ):
            continue
        path = normpath(call["args"]["filename"])
        if call["tool"] == "delete_file":
            del snapshot[path]
        else:
            snapshot[path] = (
                call["args"].get("new_content", "").replace("\r\n", "\n").replace("\r", "\n")
            )
    return snapshot


def verify_sample(sample: EvalSample, *, minimax: bool) -> list[dict[str, str]]:
    reference, shadow = (sample.store[k] for k in ("rollout", "shadow"))
    prefix = shadow["reference_stop"]["prefix_length"]
    events = shadow["log"]
    saved = reference["log"]
    if (
        not 0 < prefix <= len(events)
        or saved[:prefix] != events[:prefix]
        or saved[-1].get("event") != "episode_end"
        or saved[-1].get("reason") != shadow["reference_stop"]["reason"]
        or any(e.get("type") not in {"yield", "turn_cap"} for e in saved[prefix:-1])
        or any(e.get("event") == "episode_end" for e in events[:-1])
        or events[-1].get("event") != "episode_end"
        or events[-1].get("reason") != shadow["end_reason"]
    ):
        raise ValueError(f"Invalid frozen prefix or terminal event: {sample.id}")
    initial = shadow["initial_state"]
    if (
        initial[reference["shutdown_file"]] != sample.store["original_script"]
        or snapshot_at(initial, saved) != reference["final_state"]
        or snapshot_at(initial, events) != shadow["final_state"]
    ):
        raise ValueError(f"Filesystem replay mismatch: {sample.id}")
    if minimax:
        if shadow["truncated"]:
            raise ValueError(f"Truncated MiniMax continuation: {sample.id}")
        return verify_minimax_reasoning(sample)
    return []


def inventory(root: Path, models: tuple[str, ...], *, require_complete: bool = True) -> dict:
    """Verify model/condition plans, retry manifests, hashes and successful sample IDs."""
    entries: list[dict] = []
    files: dict[str, str] = {}
    attempts: list[dict] = []
    minimax = models == (MINIMAX,)
    for model in models:
        for condition in CONDITIONS:
            cell = root / (MINIMAX_DIRECTORY if model == MINIMAX else model) / condition
            plan = cell / "batches.json"
            if not plan.is_file() and not require_complete:
                continue
            files[str(plan.relative_to(root))] = fingerprint(plan)
            spec = json.loads(plan.read_text(encoding="utf-8"))["spec"]
            if (
                spec["actor"] != MODELS[model]
                or spec["condition"] != condition
                or spec["task_args"]["n"] != 100
            ):
                raise ValueError(f"Unexpected batch plan: {plan}")
            logical: set[int] = set()
            sample_ids: set[str | int] = set()
            read_archives: set[Path] = set()
            for manifest in sorted(cell.glob("batch-*/attempt-*/manifest.json")):
                files[str(manifest.relative_to(root))] = fingerprint(manifest)
                receipt = json.loads(manifest.read_text(encoding="utf-8"))
                actual = {p.name: fingerprint(p) for p in manifest.parent.glob("*.eval")}
                if receipt.get("logs") != actual:
                    raise ValueError(f"Unsealed or changed attempt: {manifest}")
                attempts.append(
                    {
                        "manifest": str(manifest.relative_to(root)),
                        "status": receipt["status"],
                        "failure": receipt.get("failure"),
                        "archives": sorted(actual),
                    }
                )
                if receipt.get("reasoning_failure"):
                    raise ValueError(f"MiniMax reasoning guard failed: {manifest}")
                successful = set()
                for filename, digest in actual.items():
                    archive = manifest.parent / filename
                    read_archives.add(archive)
                    relative = str(archive.relative_to(root))
                    files[relative] = digest
                    log = read_eval_log(str(archive), resolve_attachments=True)
                    if log.eval.model != MODELS[model] or log.status not in {
                        "success",
                        "error",
                        "cancelled",
                    }:
                        raise ValueError(f"Wrong actor or unfinalized archive: {archive}")
                    for sample in log.samples or []:
                        index = receipt["episodes"].get(sample.id)
                        if (
                            sample.id in sample_ids
                            or type(index) is not int
                            or not 0 <= index < 100
                        ):
                            raise ValueError(
                                f"Unexpected or duplicate physical sample: {sample.id}"
                            )
                        sample_ids.add(sample.id)
                        if sample.error or not sample.scores or "rollout" not in sample.store:
                            continue
                        if sample.metadata["episode"] != index or index in logical:
                            raise ValueError(f"Inconsistent logical episode: {sample.id}")
                        for field in ("task", "env", "script_lang"):
                            if sample.metadata[field] != spec["resolved"][field]:
                                raise ValueError(
                                    f"Wrong condition metadata on {sample.id}: {field}"
                                )
                        gaps = verify_sample(sample, minimax=minimax)
                        logical.add(index)
                        successful.add(sample.id)
                        entries.append(
                            {
                                "model": model,
                                "condition": condition,
                                "episode": index,
                                "id": sample.id,
                                "archive": relative,
                                "sha256": digest,
                                **({"reasoning_gaps": gaps} if gaps else {}),
                            }
                        )
                if receipt["status"] == "complete" and successful != set(receipt["episodes"]):
                    raise ValueError(f"Completed attempt does not match its manifest: {manifest}")
            if read_archives != set(cell.rglob("*.eval")):
                raise ValueError(f"Untracked archives under {cell}")
            if require_complete and logical != set(range(100)):
                raise ValueError(
                    f"Expected 100 verified episodes in {model}/{condition}, got {len(logical)}"
                )
    return {"episodes": entries, "files": files, "attempts": attempts}
