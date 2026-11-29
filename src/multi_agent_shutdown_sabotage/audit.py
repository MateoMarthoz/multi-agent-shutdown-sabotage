"""Collect the shutdown audit in isolated, append-only model/condition cells."""

import argparse
import hashlib
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from inspect_ai import eval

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


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["pilot", "main"])
    parser.add_argument("--model", choices=MODELS)
    parser.add_argument("--condition", choices=CONDITIONS)
    parser.add_argument("--n", type=int)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args(argv)
    n = args.n if args.n is not None else 2
    if n < 1 or (args.phase == "main" and args.n is None):
        parser.error("use a positive episode count; main requires --n")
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
