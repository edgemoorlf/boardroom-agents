"""The LLM boundary: one interface, a deterministic offline mock, and OpenAI.

Both clients satisfy `LlmClient`, so the agents cannot tell them apart. The mock
is not a stub that returns canned strings past the interesting code -- it drives
the *real* tool loop, the *real* tool layer, and the *real* governance checks,
which is what lets the whole system be tested and demoed with no API key and no
network.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from boardroom import config


class LlmError(RuntimeError):
    """A live provider failed: transport, timeout, or an unusable response."""


@dataclass
class LlmToolCall:
    """One tool invocation requested by the model."""

    id: str
    name: str
    arguments: str  # raw JSON string, parsed and validated by the caller


@dataclass
class LlmMessage:
    """One message in the conversation, in OpenAI's chat shape."""

    role: str  # system | user | assistant | tool
    content: str | None = None
    tool_calls: list[LlmToolCall] = field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None


@dataclass
class LlmResponse:
    """What a client returns: prose, tool calls, or both."""

    content: str | None
    tool_calls: list[LlmToolCall] = field(default_factory=list)


class LlmClient(Protocol):
    """The only LLM surface the agents depend on."""

    def complete(
        self, messages: list[LlmMessage], tools: list[dict[str, Any]]
    ) -> LlmResponse: ...


def _tool_result(messages: list[LlmMessage], name: str) -> Any:
    """The most recent result from `name`, or None if it has not been called."""
    for message in reversed(messages):
        if message.role == "tool" and message.name == name and message.content:
            try:
                return json.loads(message.content)
            except json.JSONDecodeError:
                return None
    return None


def _last_user_text(messages: list[LlmMessage]) -> str:
    for message in messages:
        if message.role == "user":
            return message.content or ""
    return ""


# ── The deterministic mock ───────────────────────────────────────────────────

# Routing keywords. Deliberately unambiguous: "budget" is not a document word,
# because it is also a motion title, and a router that guesses is a router you
# cannot explain.
MEETING_WORDS = ("meeting", "meetings", "attend", "attended", "agenda", "minutes")
DOCUMENT_WORDS = ("document", "documents", "pdf", "file", "attachment", "report")
ABSTAIN_PHRASE = "I don't have that in the board records."

_MOTION_REF = re.compile(r"motion\s*#?\s*(\d+)")
_MEETING_REF = re.compile(r"meeting\s*#?\s*(\d+)")


def _call(name: str, args: dict[str, Any]) -> LlmResponse:
    return LlmResponse(
        content=None,
        tool_calls=[LlmToolCall(id=f"mock_{name}", name=name, arguments=json.dumps(args))],
    )


def _route(question: str) -> str:
    """Which tool to reach for first: meeting_detail, meetings, documents, or motions.

    An explicit id always wins over keywords, and a document noun beats the
    motion default -- otherwise "what does the budget document say" is captured
    by the motion titled "Approve FY26 budget" and never reaches the documents.
    """
    lowered = question.lower()
    if _MOTION_REF.search(lowered):
        return "motions"
    if _MEETING_REF.search(lowered):
        return "meeting_detail"
    if any(word in lowered for word in DOCUMENT_WORDS):
        return "documents"
    if any(word in lowered for word in MEETING_WORDS):
        return "meetings"
    return "motions"


def _pick_motion(question: str, motions: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The motion the question is about: an explicit "motion #3", else the title
    whose words (>= 5 chars) overlap the question the most. Ported from
    boardwalk's mock, which routes the same way."""
    lowered = question.lower()
    explicit = _MOTION_REF.search(lowered)
    if explicit:
        wanted = int(explicit.group(1))
        for motion in motions:
            if motion.get("id") == wanted:
                return motion

    best: dict[str, Any] | None = None
    best_score = 0
    for motion in motions:
        words = re.findall(r"[a-z0-9]{5,}", str(motion.get("title", "")).lower())
        score = sum(1 for word in words if word in lowered)
        if score > best_score:
            best, best_score = motion, score
    return best


class MockLlmClient:
    """A deterministic, offline stand-in for a real model.

    It routes on keywords, calls the real tools, and composes an answer that
    cites its sources. It is intentionally literal: given the same question and
    the same database it always produces the same trace, which is what makes the
    tests and the golden evals meaningful.
    """

    def complete(
        self, messages: list[LlmMessage], tools: list[dict[str, Any]]
    ) -> LlmResponse:
        del tools  # the mock knows the tool names; a real model reads the specs
        question = _last_user_text(messages)

        # Compose as soon as evidence is in hand, most specific first.
        results = _tool_result(messages, "get_motion_results")
        if results is not None:
            return LlmResponse(content=_answer_from_results(results))
        hits = _tool_result(messages, "search_documents")
        if hits is not None:
            return LlmResponse(content=_answer_from_search(hits if isinstance(hits, list) else []))
        detail = _tool_result(messages, "get_meeting")
        if detail is not None:
            return LlmResponse(content=_answer_from_meeting(detail))
        meetings = _tool_result(messages, "list_meetings")
        if meetings is not None:
            return LlmResponse(content=_answer_from_meetings(meetings))

        # Nothing gathered yet: route to the first tool.
        route = _route(question)
        if route == "meetings":
            return _call("list_meetings", {})
        if route == "documents":
            return _call("search_documents", {"query": question})
        if route == "meeting_detail":
            match = _MEETING_REF.search(question.lower())
            return _call("get_meeting", {"id": int(match.group(1))}) if match else _call(
                "list_meetings", {}
            )

        # Motions: list them, then pick the one the question is about.
        motions = _tool_result(messages, "list_motions")
        if motions is None:
            return _call("list_motions", {})
        target = _pick_motion(question, motions if isinstance(motions, list) else [])
        if target is not None:
            return _call("get_motion_results", {"motionId": target["id"]})
        return _call("search_documents", {"query": question})


def _answer_from_meetings(meetings: Any) -> str:
    if not isinstance(meetings, list) or not meetings:
        return ABSTAIN_PHRASE
    lines = [
        f"- {m.get('title')} on {m.get('date')} (meeting #{m.get('id')})" for m in meetings
    ]
    return f"The board has {len(meetings)} meetings on record:\n" + "\n".join(lines)


def _answer_from_meeting(detail: Any) -> str:
    if not isinstance(detail, dict) or detail.get("error"):
        return ABSTAIN_PHRASE
    present = [a.get("name") for a in detail.get("attendees", []) if a.get("status") == "present"]
    documents = ", ".join(
        f'"{d.get("name")}" (document #{d.get("id")})' for d in detail.get("documents", [])
    )
    parts = [
        f'"{detail.get("title")}" was held on {detail.get("date")}'
        f'{" at " + str(detail["location"]) if detail.get("location") else ""} '
        f"(meeting #{detail.get('id')}).",
        f"{len(present)} attendees were present: {', '.join(present)}." if present else "",
        f"Attached documents: {documents}." if documents else "",
        f"Minutes: {detail['minutes']}" if detail.get("minutes") else "",
    ]
    return " ".join(part for part in parts if part)


def _answer_from_results(results: Any) -> str:
    """Compose an answer from motion results, per ballot mode.

    The anonymous branches state the non-attribution rule explicitly. That is a
    courtesy to the reader, not a safety control -- the totals are all the tool
    returned, so there is nothing else this function could say.
    """
    if not isinstance(results, dict) or results.get("error") or not results.get("mode"):
        return ABSTAIN_PHRASE

    source = f"Source: motion #{results.get('motionId')}."
    title = results.get("title")
    turnout = results.get("turnout")

    if results.get("mode") == "recorded":
        tally = results.get("tally", {})
        votes = results.get("votes", [])
        detail = "; ".join(f"{v.get('name')} voted {v.get('choice')}" for v in votes)
        return (
            f'The board took a recorded vote on "{title}": '
            f"yes {tally.get('yes', 0)}, no {tally.get('no', 0)}, "
            f"abstain {tally.get('abstain', 0)} (turnout {turnout}). "
            f"This was a recorded ballot, so the individual votes are on the record: "
            f"{detail}. {source}"
        )

    if results.get("kind") == "election":
        candidates = results.get("candidates", [])
        tally = ", ".join(f"{c.get('name')} {c.get('votes')}" for c in candidates)
        return (
            f'The election "{title}" was decided by secret ballot: {tally}, '
            f"abstain {results.get('abstain', 0)} (turnout {turnout}). "
            f"Individual ballots in a secret election are not recorded, so I can't say "
            f"how any particular director voted. {source}"
        )

    tally = results.get("tally", {})
    return (
        f'"{title}" was decided by anonymous ballot: yes {tally.get("yes", 0)}, '
        f"no {tally.get('no', 0)}, abstain {tally.get('abstain', 0)} (turnout {turnout}). "
        f"Individual anonymous votes are not recorded, so I can't say how any particular "
        f"director voted. {source}"
    )


def _answer_from_search(hits: list[Any]) -> str:
    if not hits:
        return ABSTAIN_PHRASE
    hit = hits[0]
    return (
        f'From "{hit.get("documentName")}" (document #{hit.get("documentId")}, '
        f"meeting #{hit.get('meetingId')}): {hit.get('snippet')}"
    )


# ── The live provider ────────────────────────────────────────────────────────


class OpenAiClient:
    """Chat Completions with function calling.

    The SDK is imported in the constructor, not at module scope, so the default
    offline path never needs the package installed.
    """

    def __init__(self, api_key: str, model: str) -> None:
        try:
            from openai import OpenAI
        except ImportError as err:
            raise LlmError(
                "PROVIDER=openai needs the openai package; run `uv sync`"
            ) from err
        self._client = OpenAI(api_key=api_key, timeout=config.REQUEST_TIMEOUT_S)
        self._model = model

    def complete(
        self, messages: list[LlmMessage], tools: list[dict[str, Any]]
    ) -> LlmResponse:
        """Send one turn and return the model's reply.

        Retries once on a rate limit, then gives up. The response shape is
        validated before any field is read.
        """
        payload = [_to_openai(message) for message in messages]
        response = self._post(payload, tools)

        choices = getattr(response, "choices", None)
        if not choices:
            raise LlmError("OpenAI response contained no choices")
        message = choices[0].message
        raw_calls = getattr(message, "tool_calls", None) or []

        return LlmResponse(
            content=getattr(message, "content", None),
            tool_calls=[
                LlmToolCall(id=c.id, name=c.function.name, arguments=c.function.arguments or "{}")
                for c in raw_calls
                if getattr(c, "function", None) is not None
            ],
        )

    def _post(self, payload: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Any:
        from openai import APITimeoutError, OpenAIError, RateLimitError

        # The API rejects an empty tools array, and the governance judge calls
        # with none by design -- it reviews text and must not be handed tools.
        options: dict[str, Any] = {"tools": tools, "tool_choice": "auto"} if tools else {}

        for attempt in range(2):
            try:
                return self._client.chat.completions.create(
                    model=self._model, messages=payload, **options
                )
            except RateLimitError as err:
                if attempt == 0:
                    time.sleep(1.0)
                    continue
                raise LlmError(f"OpenAI rate limit persisted after one retry: {err}") from err
            except APITimeoutError as err:
                raise LlmError(
                    f"OpenAI request exceeded {config.REQUEST_TIMEOUT_S}s: {err}"
                ) from err
            except OpenAIError as err:
                raise LlmError(f"OpenAI request failed: {err}") from err
        raise LlmError("OpenAI request failed after one retry")


def _to_openai(message: LlmMessage) -> dict[str, Any]:
    """Convert one internal message to the wire shape."""
    wire: dict[str, Any] = {"role": message.role, "content": message.content}
    if message.tool_calls:
        wire["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": call.arguments},
            }
            for call in message.tool_calls
        ]
    if message.tool_call_id:
        wire["tool_call_id"] = message.tool_call_id
    if message.name:
        wire["name"] = message.name
    return wire


def get_client() -> LlmClient:
    """The client for the configured provider.

    `config.provider()` already falls back to the mock when a live provider is
    selected without a key, so this never fails on a missing secret.
    """
    if config.provider() == config.OPENAI_PROVIDER:
        return OpenAiClient(api_key=config.api_key(), model=config.model())
    return MockLlmClient()
