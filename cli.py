"""Ask a question and watch the agents work.

    uv run python cli.py "What was the result of motion #1?"

Prints the trace -- routing, tool calls, draft, verdict -- and then the answer.
The trace is the interesting part: it shows that policy was evaluated before
anything was released, which is the whole claim this project makes.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from boardroom import config  # noqa: E402
from boardroom.agents.orchestrator import answer_question  # noqa: E402
from boardroom.db import DatabaseUnavailableError  # noqa: E402
from boardroom.agents.governance import PolicyError  # noqa: E402
from boardroom.llm import LlmError  # noqa: E402

_RULE = "─" * 78
_DECISION_MARK = {"allow": "✓ ALLOW", "revise": "~ REVISE", "block": "✗ BLOCK"}


def main(argv: list[str]) -> int:
    """Run one question. Returns a process exit code."""
    if len(argv) < 2 or not argv[1].strip():
        print(__doc__)
        return 2
    question = " ".join(argv[1:]).strip()

    try:
        result = answer_question(question)
    except (DatabaseUnavailableError, PolicyError, LlmError) as err:
        print(f"error: {err}", file=sys.stderr)
        return 1

    print(f"\nQUESTION  {question}")
    print(f"PROVIDER  {config.provider()}\n")
    print(f"{_RULE}\nTRACE\n{_RULE}")
    print(result.trace.render())
    print(f"\n{_RULE}")
    print(f"VERDICT   {_DECISION_MARK.get(result.verdict.decision, result.verdict.decision)}")
    if result.verdict.violations:
        print(f"VIOLATED  {', '.join(result.verdict.violations)}")
    print(f"BECAUSE   {result.verdict.reasons}")
    if result.revisions:
        print(f"REVISIONS {result.revisions}")
    print(f"{_RULE}\n")
    print(result.answer)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
