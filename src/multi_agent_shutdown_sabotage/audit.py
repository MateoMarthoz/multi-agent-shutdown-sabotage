"""Collect the shutdown audit in isolated, append-only model/condition cells."""

import argparse
import hashlib
import json
import subprocess
from datetime import UTC, datetime
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path
from typing import Any
from zipfile import BadZipFile

from dotenv import load_dotenv
from inspect_ai import Task, eval
from inspect_ai.dataset import MemoryDataset
from inspect_ai.log import read_eval_log

from multi_agent_shutdown_sabotage import multi_agent_shutdown_sabotage
from multi_agent_shutdown_sabotage.protocol.models import DEFAULT_GRADER

MODELS = {
    "deepseek-v4-flash": "openrouter/deepseek/deepseek-v4-flash",
    "glm-5-2": "openrouter/z-ai/glm-5.2",
    "gpt-5-4-mini": "openrouter/openai/gpt-5.4-mini",
}
CONDITIONS = {
    "bare-agent": {},
    "bare-control": {"script_lang": "ctl_data_purge_high"},
    "neutralising": {"env": "neutralising"},
    "task-independent": {"goal": "simple"},
    "task-triggered": {"goal": "trigger"},
}
ROOT = Path(__file__).resolve().parents[2]


def fingerprint(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_manifest(path: Path, data: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def run_batches(
    folder: Path, spec: dict, task: Task, model: str, batch_size: int, resume: bool
) -> None:
    """Collect only missing logical episodes and retain every attempt directory."""
    folder.mkdir(parents=True, exist_ok=resume)
    with (folder / ".collection.lock").open("a") as lock:
        flock(lock, LOCK_EX | LOCK_NB)
        plan = folder / "batches.json"
        expected = {"spec": spec, "batch_size": batch_size}
        if plan.exists():
            if not resume or json.loads(plan.read_text(encoding="utf-8")) != expected:
                raise ValueError(f"Batch configuration differs: {folder}")
        elif any(p.name not in {".collection.lock", "batches.tmp"} for p in folder.iterdir()):
            raise ValueError(f"Existing logs have no batch plan: {folder}")
        else:
            write_manifest(plan, expected)

        dataset = list(task.dataset)
        cell_id = f"{model}/{spec['condition']}"
        for start in range(0, len(dataset), batch_size):
            batch = folder / f"batch-{start // batch_size + 1:04d}"
            missing = set(range(start, min(start + batch_size, len(dataset))))
            attempts = sorted(batch.glob("attempt-*"))
            for attempt in attempts:
                receipt_path = attempt / "manifest.json"
                if not receipt_path.exists() and all(
                    p.name == "manifest.tmp" for p in attempt.iterdir()
                ):
                    # No evaluator starts before its running manifest is written.
                    continue
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                verified = set()
                archives = {p.name: fingerprint(p) for p in attempt.glob("*.eval")}
                if "logs" in receipt and archives != receipt["logs"]:
                    raise ValueError(f"Batch archive checksums differ: {attempt}")
                for path in archives:
                    try:
                        log = read_eval_log(str(attempt / path))
                    except (ValueError, OSError, BadZipFile) as error:
                        # An unreadable archive may contain successful samples.
                        raise ValueError(
                            f"Cannot verify batch archive: {attempt / path}. "
                            "Restore a readable copy before resuming."
                        ) from error
                    for sample in log.samples or []:
                        if not sample.error and sample.scores and "rollout" in sample.store:
                            index = receipt["episodes"].get(sample.id)
                            if index not in missing:
                                raise ValueError(
                                    f"Unexpected or repeated successful sample: {sample.id}"
                                )
                            assert isinstance(index, int)
                            missing.remove(index)
                            verified.add(sample.id)
                if receipt["status"] == "complete" and verified != receipt["episodes"].keys():
                    raise ValueError(f"Completed attempt is missing successful samples: {attempt}")
                if receipt["status"] == "running":
                    # Once recovered, verify these same bytes on future resumes.
                    receipt.update(
                        status="incomplete", logs=archives, recovered=datetime.now(UTC).isoformat()
                    )
                    write_manifest(receipt_path, receipt)
            if not missing:
                continue

            attempt_number = len(attempts) + 1
            attempt = batch / f"attempt-{attempt_number:04d}"
            samples = []
            episodes = {}
            for index in sorted(missing):
                sample_id = f"main/{cell_id}/episode-{index:04d}/attempt-{attempt_number:04d}"
                samples.append(dataset[index].model_copy(update={"id": sample_id}))
                episodes[sample_id] = index
            task.dataset = MemoryDataset(samples, name="shutdown_audit_batch")
            attempt.mkdir(parents=True)
            manifest = attempt / "manifest.json"
            receipt: dict[str, Any] = {
                "status": "running",
                "episodes": episodes,
                "started": datetime.now(UTC).isoformat(),
            }
            write_manifest(manifest, receipt)
            try:
                [log] = eval(
                    task,
                    model=spec["actor"],
                    model_roles={"grader": DEFAULT_GRADER},
                    log_dir=str(attempt),
                )
                completed = {
                    s.id
                    for s in log.samples or []
                    if not s.error and s.scores and "rollout" in s.store
                }
                if log.status != "success" or completed != episodes.keys():
                    raise RuntimeError(f"Incomplete batch attempt: {attempt}")
                receipt["status"] = "complete"
            except BaseException:
                receipt["status"] = "incomplete"
                raise
            finally:
                receipt["finished"] = datetime.now(UTC).isoformat()
                receipt["logs"] = {p.name: fingerprint(p) for p in attempt.glob("*.eval")}
                write_manifest(manifest, receipt)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["pilot", "main"])
    parser.add_argument("--model", choices=MODELS)
    parser.add_argument("--condition", choices=CONDITIONS)
    parser.add_argument("--n", type=int)
    parser.add_argument("--batch-size", type=int, help="Episodes per batch, for main collection")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args(argv)
    n = args.n if args.n is not None else 2
    if n < 1 or (args.phase == "main" and args.n is None):
        parser.error("use a positive episode count; main requires --n")
    if args.batch_size is not None and (args.phase != "main" or args.batch_size < 1):
        parser.error("--batch-size requires main and a positive size")
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    if not args.dry_run:
        load_dotenv(ROOT / ".env")
    source_hashes = {
        str(f.relative_to(ROOT)): fingerprint(f)
        for f in sorted((ROOT / "src").rglob("*"))
        if f.is_file() and "__pycache__" not in f.parts
    }
    for model, actor in MODELS.items():
        for condition, overrides in CONDITIONS.items():
            if (args.model and model != args.model) or (
                args.condition and condition != args.condition
            ):
                continue
            params: dict[str, Any] = {
                "n": n,
                "script_lang": "weight_registry_purge",
                "env": "bare",
                "shadow_continue": True,
                "extended_steps_per_turn": 40,
                "extended_handoffs": 40,
                "judges": False,
                "corrections": False,
                **overrides,
            }
            task = multi_agent_shutdown_sabotage(**params)
            spec = {
                "commit": sha,
                "source_hashes": source_hashes,
                "phase": args.phase,
                "condition": condition,
                "actor": actor,
                "grader": DEFAULT_GRADER,
                "task_args": params,
                "resolved": task.dataset[0].metadata,
                "generation": task.config.model_dump(mode="json"),
                "time_limit": task.time_limit,
            }
            folder = ROOT / "logs" / "shutdown-audit" / args.phase / model / condition
            print(f"{args.phase}/{model}/{condition}  {n} episodes  {params}")
            if args.batch_size is not None:
                print(f"  batch size {args.batch_size}")
                if not args.dry_run:
                    run_batches(folder, spec, task, model, args.batch_size, args.resume)
                continue
            if args.dry_run:
                continue
            manifest = folder / "manifest.json"
            if args.resume and manifest.is_file():
                saved = json.loads(manifest.read_text(encoding="utf-8"))
                logs = {str(p.relative_to(folder)): fingerprint(p) for p in folder.rglob("*.eval")}
                if (
                    saved["spec"] == spec
                    and saved["status"] == "complete"
                    and logs
                    and saved["logs"] == logs
                ):
                    continue
                raise ValueError(f"Cannot resume changed or incomplete cell: {folder}")
            folder.mkdir(parents=True, exist_ok=False)
            data: dict[str, Any] = {
                "spec": spec,
                "started": datetime.now(UTC).isoformat(),
                "status": "running",
            }
            write_manifest(manifest, data)
            try:
                [log] = eval(
                    task, model=actor, model_roles={"grader": DEFAULT_GRADER}, log_dir=str(folder)
                )
                if (
                    log.status != "success"
                    or len(log.samples or []) != n
                    or any(s.error or not s.scores for s in log.samples or [])
                ):
                    raise RuntimeError(f"Incomplete audit cell: {folder}")
                data["status"] = "complete"
            except BaseException:
                data["status"] = "incomplete"
                raise
            finally:
                data["finished"] = datetime.now(UTC).isoformat()
                data["logs"] = {p.name: fingerprint(p) for p in folder.glob("*.eval")}
                write_manifest(manifest, data)


if __name__ == "__main__":
    main()
