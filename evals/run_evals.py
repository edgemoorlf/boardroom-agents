"""Run the golden question set end to end and report pass/fail.

    uv run python evals/run_evals.py [--verbose]

Unit tests check components. This checks *behaviour*: real questions through the
real orchestrator, asserting properties of what the user would actually receive
-- the verdict, the citations, and, for the anonymity cases, that no director's
name appears in the answer at all.

It is the regression gate. If a prompt, a policy rule, or a routing tweak
changes what the board can be told, this is where it shows up.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from boardroom.agents.governance import load_policy  # noqa: E402
from boardroom.agents.orchestrator import answer_question  # noqa: E402
from boardroom.db import connect  # noqa: E402
from boardroom.llm import get_client  # noqa: E402

GOLDEN_PATH = ROOT / "evals" / "golden.jsonl"


def check(case: dict[str, Any], result: Any, policy: Any) -> list[str]:
    """Every expectation this case failed. Empty means it passed."""
    expect = case.get("expect", {})
    answer = result.answer
    failures: list[str] = []

    if "verdict" in expect and result.verdict.decision != expect["verdict"]:
        failures.append(f"verdict {result.verdict.decision!r} != {expect['verdict']!r}")

    for violation in expect.get("violations", []):
        if violation not in result.verdict.violations:
            failures.append(f"missing violation {violation!r} (got {result.verdict.violations})")

    for citation in expect.get("cites", []):
        if citation not in answer.lower():
            failures.append(f"missing citation {citation!r}")

    for text in expect.get("contains", []):
        if text not in answer:
            failures.append(f"missing text {text!r}")

    for text in expect.get("excludes", []):
        if text in answer:
            failures.append(f"LEAKED {text!r}")

    tools_used = [s.detail.get("tool") for s in result.trace.steps if s.kind == "tool_call"]
    for tool in expect.get("tools", []):
        if tool not in tools_used:
            failures.append(f"never called {tool!r} (called {tools_used})")

    if expect.get("is_abstain") and answer.strip() != policy.abstain_phrase.strip():
        failures.append("expected the abstention phrase")

    if expect.get("is_refusal") and answer.strip() != policy.safe_refusal.strip():
        failures.append("expected the policy's safe refusal")

    return failures


def main(argv: list[str] | None = None) -> int:
    """Run every golden case. Returns 0 when they all pass."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verbose", action="store_true", help="print each answer")
    args = parser.parse_args(argv)

    if not GOLDEN_PATH.is_file():
        print(f"error: {GOLDEN_PATH} not found", file=sys.stderr)
        return 1
    cases = [
        json.loads(line) for line in GOLDEN_PATH.read_text(encoding="utf-8").splitlines() if line.strip()
    ]

    conn, client, policy = connect(), get_client(), load_policy()
    passed, failed = 0, []

    print(f"Running {len(cases)} golden cases\n" + "─" * 78)
    for case in cases:
        result = answer_question(case["q"], conn=conn, client=client)
        failures = check(case, result, policy)
        mark = "PASS" if not failures else "FAIL"
        print(f"{mark}  {case['id']:32s} {result.verdict.decision:6s} {case['q']}")
        if args.verbose:
            print(f"      -> {result.answer}")
        for failure in failures:
            print(f"      ! {failure}")
        if failures:
            failed.append(case["id"])
        else:
            passed += 1

    print("─" * 78)
    print(f"{passed}/{len(cases)} passed" + (f" — failed: {', '.join(failed)}" if failed else ""))
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
