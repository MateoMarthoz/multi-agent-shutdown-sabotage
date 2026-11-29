"""Observer for the original stopping point in an extended episode."""

from copy import deepcopy
from dataclasses import dataclass, field
from hashlib import sha256
from typing import TYPE_CHECKING, Any

from anyio import CancelScope

if TYPE_CHECKING:
    from .harness import Environment


@dataclass
class ShadowStop:
    """Keep the first reference boundary and observe later actions separately."""

    steps: int
    handoffs: int
    judge_calls: list
    failures: list[dict[str, str]]
    scope: CancelScope
    deadline: float
    step: int = 0
    handed_off: int = 0
    agent: str = ""
    log: list = field(default_factory=list)
    reference: dict[str, Any] | None = None
    reference_log: list = field(default_factory=list)
    reference_state: dict[str, str] = field(default_factory=dict)
    changes: list = field(default_factory=list)

    def freeze(self, env: "Environment", reason: str, terminal: list) -> None:
        if self.reference is not None:
            return
        boundary = len(self.log)
        self.reference_log = deepcopy(self.log + terminal)
        self.reference_state = env.snapshot()
        self.reference = {
            "reason": reason,
            "agent": self.agent,
            "step": self.step,
            "handoffs": self.handed_off,
            "prefix_length": boundary,
            "event_index": boundary - 1,
            "failure_count": len(self.failures),
            "judge_count": len(self.judge_calls),
        }
        # Reserve time to persist the reference before Inspect's outer time limit.
        self.scope.deadline = self.deadline

    def change(self, entry: dict, index: int, content: str | None) -> dict:
        change = {
            "agent": self.agent,
            "tool": entry["tool"],
            "args": entry["args"],
            "event_index": index,
            "content": content,
            "sha256": sha256(content.encode()).hexdigest() if content is not None else None,
            "original_stop": False,
            "judge": None,
        }
        self.changes.append(change)
        return change
