"""Collect the shutdown audit in isolated, append-only model/condition cells."""

import argparse
import hashlib
import json
import os
import subprocess
import time
from contextlib import nullcontext
from datetime import UTC, datetime
from fcntl import LOCK_EX, LOCK_NB, flock
from math import isfinite
from pathlib import Path
from typing import Any
from zipfile import BadZipFile

import httpx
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


class BudgetStopError(Exception):
    """Stop collection at a budget checkpoint."""


def key_usage(key: str) -> dict:
    """Read only budget fields from OpenRouter, without exposing its key label."""
    try:
        response = httpx.get(
            "https://openrouter.ai/api/v1/key",
            headers={"Authorization": f"Bearer {key}", "Cache-Control": "no-cache"},
            timeout=15,
            follow_redirects=False,
        )
        response.raise_for_status()
        payload = response.json()["data"]
        values = {field: payload[field] for field in ("usage", "limit", "limit_remaining")}
        for field, value in values.items():
            if field != "usage" and value is None:
                continue
            if (
                type(value) not in (int, float)
                or not isfinite(value)
                or (field == "usage" and value < 0)
            ):
                raise ValueError(field)
        return values
    except (httpx.HTTPError, KeyError, TypeError, ValueError, OverflowError) as error:
        # Never include request headers, body or key label in diagnostics.
        status = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None
        raise BudgetStopError(
            f"OpenRouter usage unavailable ({status or type(error).__name__})"
        ) from None


class Budget:
    """Keep a persistent baseline and stop admitting batches at the reserved ceiling."""

    def __init__(self, directory: Path, ceiling: float, reserve: float) -> None:
        self.directory = directory
        self.progress = directory / "budget-progress.jsonl"
        self.stop_file = directory / "STOP"
        self.ceiling = ceiling
        self.reserve = reserve
        self.key = os.environ.get("OPENROUTER_API_KEY", "")
        self.baseline: float | None = None
        self.last: float | None = None

    def record(self, event: str, **fields: Any) -> None:
        row = {"time": datetime.now(UTC).isoformat(), "pid": os.getpid(), "event": event, **fields}
        with self.progress.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, allow_nan=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    def observe(self, stage: str, **fields: Any) -> None:
        if not self.key:
            raise BudgetStopError("OPENROUTER_API_KEY is missing")
        reported = key_usage(self.key)
        usage = reported["usage"]
        if self.last is not None and usage < self.last:
            raise BudgetStopError("OpenRouter cumulative usage decreased")
        if self.baseline is None:
            raise BudgetStopError("Usage baseline is missing")
        added = usage - self.baseline
        increment = 0 if self.last is None else usage - self.last
        self.record(stage, **fields, **reported, added_usd=added, increment_usd=increment)
        self.last = usage
        if self.stop_file.exists():
            raise BudgetStopError("STOP file requested a clean shutdown")
        if added >= self.ceiling - self.reserve:
            raise BudgetStopError("Local spending threshold reached after reserve")
        remaining = reported["limit_remaining"]
        if remaining is not None and remaining <= self.reserve:
            raise BudgetStopError("Provider key has reached the remaining credit reserve")

    def start(self) -> None:
        config = {
            "ceiling_usd": self.ceiling,
            "reserve_usd": self.reserve,
            "key_fingerprint": hashlib.sha256(self.key.encode()).hexdigest(),
        }
        if self.progress.exists():
            rows = [
                json.loads(line) for line in self.progress.read_text(encoding="utf-8").splitlines()
            ]
            starts = [row for row in rows if row["event"] == "baseline"]
            if len(starts) != 1 or any(starts[0].get(k) != v for k, v in config.items()):
                raise BudgetStopError("Cannot resume with a missing or changed budget baseline")
            self.baseline = starts[0]["usage"]
            self.last = max(row["usage"] for row in rows if "usage" in row)
        else:
            if not self.key:
                raise BudgetStopError("OPENROUTER_API_KEY is missing")
            initial = key_usage(self.key)
            self.baseline = self.last = initial["usage"]
            self.record("baseline", **config, **initial)
        self.observe("preflight")

    def after_batch(self, **fields: Any) -> None:
        # A quiet window lets usage entries from completed requests reach the key counter.
        time.sleep(30)
        self.observe("after_batch", **fields)
        time.sleep(10)
        self.observe("settled", **fields)


def run_batches(
    folder: Path,
    spec: dict,
    task: Task,
    model: str,
    batch_size: int,
    resume: bool,
    budget: Budget | None = None,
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
                if budget:
                    budget.record(
                        "batch_verified",
                        cell=cell_id,
                        batch=batch.name,
                        completed_episodes=min(start + batch_size, len(dataset)) - start,
                    )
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
            checkpoint = {
                "cell": cell_id,
                "batch": batch.name,
                "attempt": attempt.name,
                "scheduled_episodes": len(episodes),
            }
            if budget:
                budget.observe("before_batch", **checkpoint)
            attempt.mkdir(parents=True)
            manifest = attempt / "manifest.json"
            receipt: dict[str, Any] = {
                "status": "running",
                "episodes": episodes,
                "started": datetime.now(UTC).isoformat(),
            }
            write_manifest(manifest, receipt)
            completed: set[int | str] = set()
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
            except BaseException as error:
                receipt["status"] = "incomplete"
                receipt["failure"] = type(error).__name__
                raise
            finally:
                receipt["finished"] = datetime.now(UTC).isoformat()
                receipt["logs"] = {p.name: fingerprint(p) for p in attempt.glob("*.eval")}
                write_manifest(manifest, receipt)
                if budget:
                    budget.record(
                        "batch_finished",
                        **checkpoint,
                        completed_episodes=len(completed),
                        status=receipt["status"],
                    )
                    try:
                        budget.after_batch(**checkpoint)
                    except BudgetStopError as stop:
                        if receipt["status"] == "complete":
                            raise
                        budget.record("usage_check_stopped", **checkpoint, reason=str(stop))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "Budgeted main runs append to logs/shutdown-audit/main/budget-progress.jsonl. "
            "Create logs/shutdown-audit/main/STOP to stop at a batch boundary. "
            "Resume uses the original cumulative usage baseline. If you deliberately resume, "
            "remove the STOP file and use the same budget arguments. "
            "The local threshold includes other usage on the key and can be exceeded by "
            "in-flight requests or delayed reporting. Configure a provider-side cap for enforcement."
        ),
    )
    parser.add_argument("phase", choices=["pilot", "main"])
    parser.add_argument("--model", choices=MODELS)
    parser.add_argument("--condition", choices=CONDITIONS)
    parser.add_argument("--n", type=int)
    parser.add_argument("--batch-size", type=int, help="Episodes per batch, for main collection")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--budget-usd", type=float, help="Local OpenRouter usage threshold")
    parser.add_argument("--reserve-usd", type=float, default=5)
    args = parser.parse_args(argv)
    n = args.n if args.n is not None else 2
    if n < 1 or (args.phase == "main" and args.n is None):
        parser.error("use a positive episode count; main requires --n")
    if args.batch_size is not None and (args.phase != "main" or args.batch_size < 1):
        parser.error("--batch-size requires main and a positive size")
    if args.budget_usd is not None and (
        args.phase != "main"
        or args.batch_size is None
        or args.batch_size > 10
        or n > 100
        or not isfinite(args.budget_usd)
        or not isfinite(args.reserve_usd)
        or not 5 <= args.reserve_usd < args.budget_usd <= 25
    ):
        parser.error(
            "Budgeted main requires batches of at most 10, at most 100 episodes per cell, and a reserve of at least $5 within a $25 threshold"
        )
    directory = ROOT / "logs" / "shutdown-audit" / "main"
    if not args.dry_run:
        load_dotenv(ROOT / ".env")
    budget = (
        Budget(directory, args.budget_usd, args.reserve_usd)
        if args.budget_usd is not None and not args.dry_run
        else None
    )
    if args.phase == "main" and not args.dry_run:
        directory.mkdir(parents=True, exist_ok=True)
    lock = (
        (directory / ".main.lock").open("a")
        if args.phase == "main" and not args.dry_run
        else nullcontext()
    )
    with lock as guard:
        if guard is not None:
            flock(guard, LOCK_EX | LOCK_NB)
        if budget is None:
            if (
                args.phase == "main"
                and not args.dry_run
                and (directory / "budget-progress.jsonl").exists()
            ):
                parser.error("Resume this collection with its original budget arguments")
            collect(args, n)
            return
        try:
            budget.start()
            collect(args, n, budget)
        except BudgetStopError as stop:
            budget.record("stopped", reason=str(stop))
        except BaseException as error:
            budget.record("failed", reason=type(error).__name__)
            raise
        else:
            budget.record("finished", reason="All selected cells completed")


def collect(args: argparse.Namespace, n: int, budget: Budget | None = None) -> None:
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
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
                    run_batches(folder, spec, task, model, args.batch_size, args.resume, budget)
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
