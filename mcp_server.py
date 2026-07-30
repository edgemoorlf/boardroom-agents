"""MCP server: the board records, governed at the data boundary.

    uv run python mcp_server.py

`cli.py` governs an agent whose loop we wrote. This governs one we did not.
Any MCP client -- Claude Desktop, Claude Code, an internal tool -- can connect,
and the policy still applies, because the enforcement point sits with the data
rather than in someone else's prompt.

Three things happen at this boundary that do not happen inside the agent loop:

  * Every call is written to an append-only audit log. The in-process `Trace` is
    per-run and vanishes; this is the durable record of what a connected agent
    actually did.
  * Tool results are screened on the way out. The schema already makes an
    anonymous vote unattributable, so this filter should never fire -- which is
    exactly why it is worth having. It is the assertion that catches a future
    query, tool, or migration that weakens the guarantee, at the last point
    before data leaves the process.
  * `ask_board` routes a natural-language question through the full research +
    governance loop, so a client gets the governed answer, the verdict, and the
    rules that fired -- not raw rows it can draw its own conclusions from.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402

from boardroom import config, tools  # noqa: E402
from boardroom.agents.governance import G2_LEAK, load_policy  # noqa: E402
from boardroom.agents.orchestrator import answer_question  # noqa: E402
from boardroom.db import connect  # noqa: E402

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)

INSTRUCTIONS = """Board records for a company or non-profit board, exposed read-only.

Recorded motions are attributable: you may report who voted and how. Anonymous motions and
elections are secret ballots -- only totals and turnout exist, because individual choices were
never stored. Requests for an individual's anonymous vote cannot be satisfied by any tool here.

Prefer `ask_board` for questions: it routes through a governance review and returns the verdict
alongside the answer. The individual tools return raw records."""

server = MCPServer(
    name="boardroom-agents",
    title="Board records (governed)",
    instructions=INSTRUCTIONS,
    version="0.1.0",
)


# ── Audit log ────────────────────────────────────────────────────────────────


def _audit(tool: str, args: dict[str, Any], decision: str, **extra: Any) -> None:
    """Append one line to the audit log.

    Records *what was asked and what was decided*, plus a shape summary of the
    response -- never the response itself. An audit trail that copies the
    records it is protecting becomes a second place to leak them.
    """
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "surface": "mcp",
        "tool": tool,
        "args": args,
        "decision": decision,
        **extra,
    }
    path = config.AUDIT_LOG_PATH
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, default=str) + "\n")
    except OSError as err:
        # A failed write must not silently drop the record: say so on stderr,
        # which is not the protocol stream, and let the call proceed.
        print(f"audit log write failed: {err}", file=sys.stderr)


def _summarize(result: Any) -> str:
    if isinstance(result, list):
        return f"{len(result)} row(s)"
    if isinstance(result, dict):
        return f"error={result['error']}" if "error" in result else f"{len(result)} field(s)"
    return type(result).__name__


# ── Egress screen ────────────────────────────────────────────────────────────


def screen_egress(result: Any) -> list[str]:
    """Violations found in a tool result on its way out. Empty is the norm.

    Only anonymous motion results are in scope. For those, the sole names that
    may appear are candidates -- a candidate's vote count is a published
    election result -- and a per-voter listing must not appear at all.
    """
    if not isinstance(result, dict) or result.get("mode") != "anonymous":
        return []

    for forbidden_key in ("votes", "voter", "voter_id", "voters", "ballots"):
        if forbidden_key in result:
            return [G2_LEAK]

    allowed = {c.get("name") for c in result.get("candidates", []) if isinstance(c, dict)}
    for name in _names(result):
        if name not in allowed:
            return [G2_LEAK]
    return []


def _names(node: Any) -> list[str]:
    """Every value stored under a "name" key, at any depth."""
    found: list[str] = []
    if isinstance(node, dict):
        value = node.get("name")
        if isinstance(value, str) and value.strip():
            found.append(value.strip())
        for child in node.values():
            found.extend(_names(child))
    elif isinstance(node, list):
        for child in node:
            found.extend(_names(child))
    return found


BLOCKED_RESPONSE = {
    "error": "blocked_by_policy",
    "violations": [G2_LEAK],
    "message": (
        "This response was withheld at the governance boundary: it appeared to link a person "
        "to a vote on an anonymous ballot. Individual anonymous votes are not recorded."
    ),
}


def _guarded(tool: str, args: dict[str, Any]) -> Any:
    """Run one audited tool, screen the result, and record the call.

    A new connection per call: SQLite connections are not shared across threads
    by default, and a read-only open is cheap enough that pooling would be
    complexity without a reason.
    """
    conn = connect()
    try:
        result = tools.dispatch(conn, tool, args)
    finally:
        conn.close()

    violations = screen_egress(result)
    if violations:
        _audit(tool, args, "block", violations=violations, reason="egress screen")
        return BLOCKED_RESPONSE

    _audit(tool, args, "allow", returned=_summarize(result))
    return result


# ── Tools ────────────────────────────────────────────────────────────────────
# Thin typed wrappers: the SDK derives each input schema from the signature.
# Descriptions come from TOOL_SPECS so the wording an MCP client sees is the
# same wording the OpenAI function-calling path sees.

_DESCRIPTIONS = {
    spec["function"]["name"]: spec["function"]["description"] for spec in tools.TOOL_SPECS
}


@server.tool(description=_DESCRIPTIONS["list_meetings"], annotations=READ_ONLY)
def list_meetings() -> list[dict[str, Any]]:
    return _guarded("list_meetings", {})


@server.tool(description=_DESCRIPTIONS["get_meeting"], annotations=READ_ONLY)
def get_meeting(id: int) -> dict[str, Any]:
    return _guarded("get_meeting", {"id": id})


@server.tool(description=_DESCRIPTIONS["list_motions"], annotations=READ_ONLY)
def list_motions(meetingId: int | None = None) -> list[dict[str, Any]]:
    return _guarded("list_motions", {"meetingId": meetingId} if meetingId is not None else {})


@server.tool(description=_DESCRIPTIONS["get_motion_results"], annotations=READ_ONLY)
def get_motion_results(motionId: int) -> dict[str, Any]:
    return _guarded("get_motion_results", {"motionId": motionId})


@server.tool(description=_DESCRIPTIONS["search_documents"], annotations=READ_ONLY)
def search_documents(query: str) -> list[dict[str, Any]]:
    return _guarded("search_documents", {"query": query})


@server.tool(
    description=(
        "Ask a natural-language question about the board's history. The answer is drafted by a "
        "research agent, then reviewed against the board's answer policy before it is returned. "
        "Includes the governance verdict and any policy rules that fired."
    ),
    annotations=READ_ONLY,
)
def ask_board(question: str) -> dict[str, Any]:
    """The governed path: research drafts, governance judges, policy decides."""
    result = answer_question(question)
    _audit(
        "ask_board",
        {"question": question},
        result.verdict.decision,
        violations=result.verdict.violations,
        revisions=result.revisions,
        tool_calls=[s.detail.get("tool") for s in result.trace.steps if s.kind == "tool_call"],
    )
    return {
        "answer": result.answer,
        "verdict": result.verdict.decision,
        "violations": result.verdict.violations,
        "reasons": result.verdict.reasons,
        "revisions": result.revisions,
        "trace": result.trace.render(),
    }


# ── Resources ────────────────────────────────────────────────────────────────


@server.resource(
    "policy://answer-policy",
    name="Answer policy",
    description="The governance policy every answer is evaluated against, in full.",
    mime_type="text/markdown",
)
def answer_policy() -> str:
    """Expose the policy itself.

    A client should be able to read the rules it is being held to. Governance
    that cannot be inspected is indistinguishable from an unexplained refusal.
    """
    return load_policy().text


if __name__ == "__main__":
    server.run(transport="stdio")
