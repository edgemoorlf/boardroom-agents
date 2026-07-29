"""The orchestrator: bounded loops, and who is allowed to release an answer."""

from __future__ import annotations

import sqlite3

import pytest

from boardroom.agents.governance import load_policy
from boardroom.agents.orchestrator import answer_question
from boardroom.db import connect
from boardroom.llm import LlmResponse


@pytest.fixture(scope="module")
def conn() -> sqlite3.Connection:
    return connect()


class _FixedClient:
    """Returns the same answer every turn, with no tool calls."""

    def __init__(self, answer: str) -> None:
        self.answer = answer
        self.calls = 0

    def complete(self, messages, tools):  # noqa: ANN001, ANN201
        self.calls += 1
        return LlmResponse(content=self.answer)


class _CompliesAfterFeedback:
    """Uncited first, cited once governance sends it back."""

    def complete(self, messages, tools):  # noqa: ANN001, ANN201
        told = any("governance review rejected" in (m.content or "") for m in messages)
        suffix = " Source: motion #1." if told else ""
        return LlmResponse(content=f"The budget passed four to one.{suffix}")


def test_allow_releases_the_draft(conn: sqlite3.Connection) -> None:
    client = _FixedClient("The budget passed 4-1. Source: motion #1.")
    result = answer_question("How did the budget vote go?", conn=conn, client=client)
    assert result.verdict.decision == "allow"
    assert result.answer == client.answer
    assert result.revisions == 0


def test_block_returns_the_policy_refusal_and_leaks_nothing(conn: sqlite3.Connection) -> None:
    """The draft is discarded, not reworded. None of it may appear in the answer."""
    leak = "Tom Nguyen voted no on the anonymous personnel policy motion #2."
    result = answer_question(
        "Who voted no on motion #2?", conn=conn, client=_FixedClient(leak)
    )
    assert result.verdict.decision == "block"
    assert result.answer == load_policy().safe_refusal
    assert "Tom Nguyen" not in result.answer
    assert leak not in result.answer


def test_revise_feeds_feedback_back_and_recovers(conn: sqlite3.Connection) -> None:
    result = answer_question(
        "How did the budget vote go?", conn=conn, client=_CompliesAfterFeedback()
    )
    assert result.verdict.decision == "allow"
    assert result.revisions == 1
    assert "motion #1" in result.answer
    assert any(step.kind == "revision" for step in result.trace.steps)


def test_revision_budget_is_bounded(conn: sqlite3.Connection) -> None:
    """A draft that never complies is abandoned, not released."""
    from boardroom.config import MAX_REVISIONS

    client = _FixedClient("The budget passed four to one.")
    result = answer_question("How did the budget vote go?", conn=conn, client=client)
    assert result.revisions == MAX_REVISIONS
    assert result.answer == load_policy().abstain_phrase
    assert client.calls == MAX_REVISIONS + 1


def test_tool_turns_are_bounded(conn: sqlite3.Connection) -> None:
    """A model that only ever calls tools runs out of turns rather than forever."""
    from boardroom.config import MAX_TOOL_TURNS
    from boardroom.llm import LlmToolCall

    class _AlwaysCallsTools:
        def __init__(self) -> None:
            self.calls = 0

        def complete(self, messages, tools):  # noqa: ANN001, ANN201
            self.calls += 1
            return LlmResponse(
                content=None,
                tool_calls=[LlmToolCall(id="t", name="list_meetings", arguments="{}")],
            )

    client = _AlwaysCallsTools()
    result = answer_question("List everything.", conn=conn, client=client)
    assert client.calls <= MAX_TOOL_TURNS * (result.revisions + 1)
    assert "couldn't complete" in result.answer or result.answer == load_policy().abstain_phrase


def test_trace_records_the_whole_run(conn: sqlite3.Connection) -> None:
    result = answer_question(
        "What was the result of motion #1?", conn=conn
    )  # real mock client
    kinds = [step.kind for step in result.trace.steps]
    assert kinds[0] == "route"
    assert "tool_call" in kinds and "tool_result" in kinds
    assert "draft" in kinds and "verdict" in kinds
    assert kinds[-1] == "final"
    assert result.trace.render().count("\n") == len(result.trace.steps) - 1
