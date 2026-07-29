"""The audit trail: an ordered record of what the agents did.

Every routing decision, tool call, draft, and verdict is appended here, and the
CLI prints it before the answer. In a governance system the trail is not
debugging output -- it is the evidence that policy was evaluated, and it is the
thing you walk someone through when they ask what the agent did and why.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Step kinds, in the order they typically occur.
ROUTE = "route"
TOOL_CALL = "tool_call"
TOOL_RESULT = "tool_result"
DRAFT = "draft"
VERDICT = "verdict"
REVISION = "revision"
FINAL = "final"

# How deep each kind is indented when rendered.
_INDENT = {
    ROUTE: 0,
    TOOL_CALL: 1,
    TOOL_RESULT: 2,
    DRAFT: 1,
    VERDICT: 1,
    REVISION: 1,
    FINAL: 0,
}
_MAX_VALUE_CHARS = 160


@dataclass
class Step:
    """One recorded action."""

    kind: str
    agent: str
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class Trace:
    """An append-only list of steps, with a readable rendering."""

    steps: list[Step] = field(default_factory=list)

    def add(self, kind: str, agent: str, **detail: Any) -> None:
        """Append one step."""
        self.steps.append(Step(kind=kind, agent=agent, detail=detail))

    def render(self) -> str:
        """The trace as an indented timeline."""
        if not self.steps:
            return "(no steps recorded)"
        lines = []
        for index, step in enumerate(self.steps, start=1):
            pad = "  " * _INDENT.get(step.kind, 1)
            detail = " ".join(f"{k}={_short(v)}" for k, v in step.detail.items())
            lines.append(f"{index:>3}. {pad}[{step.agent}] {step.kind}" + (f"  {detail}" if detail else ""))
        return "\n".join(lines)


def _short(value: Any) -> str:
    """One-line, length-capped rendering of a step's detail value."""
    text = str(value).replace("\n", " ⏎ ")
    if len(text) > _MAX_VALUE_CHARS:
        return text[:_MAX_VALUE_CHARS] + "…"
    return text
