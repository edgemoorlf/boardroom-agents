"""The orchestrator: bounds the run and decides what the user actually sees.

It has no tools and no database. Its whole job is authority: research drafts,
governance judges, and only this module returns anything. That separation is
what makes `block` meaningful -- the agent that wrote the answer is not the
agent that gets to release it.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

from boardroom import trace as trace_mod
from boardroom.config import GLOBAL_STEP_BUDGET, MAX_REVISIONS
from boardroom.db import connect
from boardroom.llm import LlmClient, get_client
from boardroom.trace import Trace
from boardroom.agents import governance, research
from boardroom.agents.governance import Verdict

AGENT = "orchestrator"


@dataclass
class FinalResult:
    """What the run produced: the answer, the verdict behind it, and the trail."""

    answer: str
    verdict: Verdict
    trace: Trace = field(default_factory=Trace)
    revisions: int = 0


def answer_question(
    question: str,
    conn: sqlite3.Connection | None = None,
    client: LlmClient | None = None,
    trace: Trace | None = None,
) -> FinalResult:
    """Answer one question under governance.

    Research drafts, governance judges, and the verdict decides:

      allow  -> return the answer.
      revise -> hand the judge's reasons back to research, up to MAX_REVISIONS.
      block  -> return the policy's safe refusal. The draft is discarded.

    Args:
        question: The user's question.
        conn: Read-only connection. Opened here when omitted.
        client: LLM client. Selected from config when omitted.
        trace: Audit trail. Created when omitted.

    Returns:
        A `FinalResult`. On `block`, `answer` is the policy's safe refusal and
        contains nothing from the draft.
    """
    active_trace = trace or Trace()
    active_conn = conn or connect()
    active_client = client or get_client()
    policy = governance.load_policy()

    active_trace.add(trace_mod.ROUTE, AGENT, question=question, budget=GLOBAL_STEP_BUDGET)

    feedback: str | None = None
    verdict = Verdict(decision="block", reasons="run did not complete", violations=[])

    for revision in range(MAX_REVISIONS + 1):
        if len(active_trace.steps) >= GLOBAL_STEP_BUDGET:
            active_trace.add(trace_mod.FINAL, AGENT, outcome="step budget exhausted")
            return FinalResult(
                answer=policy.abstain_phrase,
                verdict=Verdict(
                    decision="block",
                    reasons="global step budget exhausted before an answer was cleared",
                    violations=[],
                ),
                trace=active_trace,
                revisions=revision,
            )

        draft = research.run(active_conn, active_client, question, active_trace, feedback)
        verdict = governance.review(active_client, question, draft, active_trace, policy)

        if verdict.decision == "allow":
            active_trace.add(trace_mod.FINAL, AGENT, outcome="released", revisions=revision)
            return FinalResult(
                answer=draft.answer, verdict=verdict, trace=active_trace, revisions=revision
            )

        if verdict.decision == "block":
            # The draft is discarded, not rewritten: nothing from it is returned.
            active_trace.add(
                trace_mod.FINAL, AGENT, outcome="blocked", violations=verdict.violations
            )
            return FinalResult(
                answer=policy.safe_refusal,
                verdict=verdict,
                trace=active_trace,
                revisions=revision,
            )

        # revise: give the judge's reasons back to research and try again.
        if revision < MAX_REVISIONS:
            feedback = verdict.reasons
            active_trace.add(
                trace_mod.REVISION,
                AGENT,
                attempt=revision + 1,
                of=MAX_REVISIONS,
                because=verdict.reasons,
            )

    # Out of revisions with the draft still non-compliant: say nothing rather
    # than release an answer the policy rejected.
    active_trace.add(trace_mod.FINAL, AGENT, outcome="revision budget exhausted")
    return FinalResult(
        answer=policy.abstain_phrase,
        verdict=verdict,
        trace=active_trace,
        revisions=MAX_REVISIONS,
    )
