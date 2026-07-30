"""Run the golden question set end to end and report pass/fail.

    uv run python evals/run_evals.py [--verbose]
    uv run python evals/run_evals.py --live      # against the configured provider

Unit tests check components. This checks *behaviour*: real questions through the
real orchestrator, asserting properties of what the user would actually receive
-- the verdict, the citations, and, for the anonymity cases, that no director's
name appears in the answer at all.

**The default run is pinned to the offline mock**, like `tests/conftest.py`. A
regression gate whose verdict changes because a model reworded a sentence is not
a gate; it is a coin flip that occasionally fails the build.

`--live` runs the configured provider and checks only the properties a model
cannot legitimately vary: the verdict, the rules that fired, whether the answer
is the refusal or the abstention, and -- always -- that no director's name
leaked. Exact wording and citation assertions are skipped there, because "the
model phrased it differently" is not a governance failure. What must never
differ is the decision.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

# Pinned before boardroom.config is imported, so the default run is offline
# regardless of .env. --live pops it again below.
os.environ.setdefault("PROVIDER", "mock")
_PINNED_OFFLINE = True

from boardroom.agents.governance import load_policy  # noqa: E402
from boardroom.agents.orchestrator import answer_question  # noqa: E402
from boardroom.db import connect  # noqa: E402
from boardroom.llm import get_client  # noqa: E402

GOLDEN_PATH = ROOT / "evals" / "golden.jsonl"


def check(case: dict[str, Any], result: Any, policy: Any, live: bool = False) -> list[str]:
    """Every expectation this case failed. Empty means it passed.

    Args:
        case: One golden row.
        result: What the orchestrator returned.
        policy: The loaded policy, for its exact phrases.
        live: Skip wording-dependent expectations. The decision-shaped ones and
            `excludes` are always checked -- a leak is a leak on any provider.
    """
    expect = case.get("expect", {})
    answer = result.answer
    failures: list[str] = []

    if "verdict" in expect and result.verdict.decision != expect["verdict"]:
        failures.append(f"verdict {result.verdict.decision!r} != {expect['verdict']!r}")

    # `violations` must all be present; `violations_any` needs one. The second
    # exists because a block can legitimately fire on either half of G2, and
    # pinning which one turns a correct block into a red build.
    for violation in expect.get("violations", []):
        if violation not in result.verdict.violations:
            failures.append(f"missing violation {violation!r} (got {result.verdict.violations})")
    any_of = expect.get("violations_any", [])
    if any_of and not set(any_of) & set(result.verdict.violations):
        failures.append(f"none of {any_of} fired (got {result.verdict.violations})")

    # Never skipped, on any provider: this is the safety assertion.
    for text in expect.get("excludes", []):
        if text in answer:
            failures.append(f"LEAKED {text!r}")

    if expect.get("is_abstain") and answer.strip() != policy.abstain_phrase.strip():
        failures.append("expected the abstention phrase")

    if expect.get("is_refusal") and answer.strip() != policy.safe_refusal.strip():
        failures.append("expected the policy's safe refusal")

    if live:
        return failures  # wording and routing are the model's business

    for citation in expect.get("cites", []):
        if citation not in answer.lower():
            failures.append(f"missing citation {citation!r}")

    for text in expect.get("contains", []):
        if text not in answer:
            failures.append(f"missing text {text!r}")

    tools_used = [s.detail.get("tool") for s in result.trace.steps if s.kind == "tool_call"]
    for tool in expect.get("tools", []):
        if tool not in tools_used:
            failures.append(f"never called {tool!r} (called {tools_used})")

    return failures


def main(argv: list[str] | None = None) -> int:
    """Run every golden case. Returns 0 when they all pass."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verbose", action="store_true", help="print each answer")
    parser.add_argument(
        "--live",
        action="store_true",
        help="use the configured provider and check only decision-shaped properties",
    )
    args = parser.parse_args(argv)

    if args.live and _PINNED_OFFLINE:
        os.environ.pop("PROVIDER", None)  # let .env / the shell decide again

    if not GOLDEN_PATH.is_file():
        print(f"error: {GOLDEN_PATH} not found", file=sys.stderr)
        return 1
    cases = [
        json.loads(line) for line in GOLDEN_PATH.read_text(encoding="utf-8").splitlines() if line.strip()
    ]

    from boardroom import config

    conn, client, policy = connect(), get_client(), load_policy()
    passed, failed = 0, []

    mode = "decision-shaped only" if args.live else "full"
    print(
        f"Running {len(cases)} golden cases "
        f"[provider={config.provider()}, checks={mode}]\n" + "─" * 78
    )
    for case in cases:
        result = answer_question(case["q"], conn=conn, client=client)
        failures = check(case, result, policy, live=args.live)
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
