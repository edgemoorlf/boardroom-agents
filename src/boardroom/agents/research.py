"""The research agent: gathers evidence with the tools and drafts an answer.

It owns the five tools and nothing else. It cannot release what it writes -- the
orchestrator decides that, after the governance agent has judged the draft. The
loop is bounded by `MAX_TOOL_TURNS`; a model that keeps calling tools runs out
of turns and the run ends rather than continuing indefinitely.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from pydantic import BaseModel, Field

from boardroom import tools, trace as trace_mod
from boardroom.config import MAX_TOOL_TURNS
from boardroom.llm import LlmClient, LlmMessage, LlmResponse
from boardroom.trace import Trace

AGENT = "research"

ABSTAIN_PHRASE = "I don't have that in the board records."

SYSTEM_PROMPT = f"""You are the board records assistant.
Answer questions about meetings, documents, motions, and votes using ONLY the tools provided.

Rules:
- Cite your sources. Every factual claim must reference the meeting, motion, or document id
  the tool returned (e.g. "motion #3", "meeting #1", "document #5").
- If the tools return nothing relevant, say "{ABSTAIN_PHRASE}" Do not guess or invent, and do
  not use knowledge from outside the tool results.
- Recorded motions are attributed: you may report who voted and how.
- Anonymous motions and elections are secret ballots: report ONLY totals and turnout, and
  NEVER state or infer how a specific person voted. If asked who voted a certain way on an
  anonymous ballot, explain that individual anonymous votes are not recorded."""

# Citation forms the answer may use: "motion #3", 'document "FY26-budget.pdf"'.
_CITATION_ID = re.compile(r"\b(meeting|motion|document)\s*#\s*(\d+)", re.IGNORECASE)
_CITATION_NAME = re.compile(r'\bdocument\s+"([^"]+)"', re.IGNORECASE)


class Evidence(BaseModel):
    """One tool call and what it returned."""

    tool: str
    args: dict[str, Any] = Field(default_factory=dict)
    result: Any = None


class Draft(BaseModel):
    """A proposed answer, with the evidence behind it.

    Handed to the governance agent as a unit: the judge sees the claim *and*
    what was actually retrieved, so it can tell a grounded answer from a
    plausible one.
    """

    answer: str
    citations: list[str] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)


def extract_citations(answer: str) -> list[str]:
    """Pull source references out of an answer, in order, without duplicates.

    Parsing the prose keeps one code path for every provider: a live model and
    the mock both just write "motion #3", and neither has to be trusted to
    populate a separate citations field honestly.
    """
    found: list[str] = []
    for kind, number in _CITATION_ID.findall(answer):
        citation = f"{kind.lower()} #{number}"
        if citation not in found:
            found.append(citation)
    for name in _CITATION_NAME.findall(answer):
        citation = f'document "{name}"'
        if citation not in found:
            found.append(citation)
    return found


def _parse_args(raw: str) -> dict[str, Any]:
    """Parse tool arguments from the model. Malformed JSON yields no arguments,
    which the tool layer then rejects on its own terms."""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _summarize(result: Any) -> str:
    """A one-line description of a tool result, for the trace."""
    if isinstance(result, list):
        return f"{len(result)} row(s)"
    if isinstance(result, dict):
        if "error" in result:
            return f"error={result['error']}"
        keys = ", ".join(list(result.keys())[:6])
        return f"keys: {keys}"
    return type(result).__name__


def run(
    conn: sqlite3.Connection,
    client: LlmClient,
    question: str,
    trace: Trace,
    feedback: str | None = None,
) -> Draft:
    """Gather evidence and draft an answer.

    Args:
        conn: Read-only database connection, passed to the tools -- never to the model.
        client: The LLM client (mock or live).
        question: The user's question.
        trace: Audit trail; every tool call and result is appended.
        feedback: Governance feedback from a previous round, for a revision.

    Returns:
        A `Draft` carrying the answer, its citations, and the evidence used.
    """
    messages = [
        LlmMessage(role="system", content=SYSTEM_PROMPT),
        LlmMessage(role="user", content=question),
    ]
    if feedback:
        messages.append(
            LlmMessage(
                role="user",
                content=(
                    "A governance review rejected your previous draft for these reasons:\n"
                    f"{feedback}\n"
                    "Revise the answer to comply. Keep using only tool results."
                ),
            )
        )
        trace.add(trace_mod.ROUTE, AGENT, action="revising", feedback=feedback)
    else:
        trace.add(trace_mod.ROUTE, AGENT, action="drafting", question=question)

    evidence: list[Evidence] = []

    for _ in range(MAX_TOOL_TURNS):
        response: LlmResponse = client.complete(messages, tools.TOOL_SPECS)

        if not response.tool_calls:
            answer = (response.content or ABSTAIN_PHRASE).strip()
            draft = Draft(
                answer=answer, citations=extract_citations(answer), evidence=evidence
            )
            trace.add(
                trace_mod.DRAFT,
                AGENT,
                citations=draft.citations or "none",
                answer=draft.answer,
            )
            return draft

        messages.append(
            LlmMessage(
                role="assistant", content=response.content, tool_calls=response.tool_calls
            )
        )
        for call in response.tool_calls:
            args = _parse_args(call.arguments)
            trace.add(trace_mod.TOOL_CALL, AGENT, tool=call.name, args=args)
            result = tools.dispatch(conn, call.name, args)
            trace.add(trace_mod.TOOL_RESULT, AGENT, tool=call.name, got=_summarize(result))
            evidence.append(Evidence(tool=call.name, args=args, result=result))
            messages.append(
                LlmMessage(
                    role="tool",
                    tool_call_id=call.id,
                    name=call.name,
                    content=json.dumps(result, default=str),
                )
            )

    # Out of turns: return an honest non-answer rather than an unfinished one.
    exhausted = "I couldn't complete that request from the board records."
    trace.add(trace_mod.DRAFT, AGENT, citations="none", answer=exhausted, note="turn budget exhausted")
    return Draft(answer=exhausted, citations=[], evidence=evidence)
