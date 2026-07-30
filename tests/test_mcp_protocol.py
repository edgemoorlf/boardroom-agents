"""End-to-end MCP over real stdio: spawn the server and talk to it.

Slower than the rest of the suite (it starts a subprocess), and forced onto
PROVIDER=mock so it needs no key and no network. This is the test that fails if
an SDK upgrade renames something -- which is better than finding out while
sharing a screen.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parent.parent


def _params() -> StdioServerParameters:
    env = dict(os.environ)
    env["PROVIDER"] = "mock"  # deterministic, offline
    env.pop("OPENAI_API_KEY", None)
    return StdioServerParameters(
        command=sys.executable,
        args=[str(ROOT / "mcp_server.py")],
        env=env,
        cwd=str(ROOT),
    )


async def _session_run(body):  # noqa: ANN001
    async with stdio_client(_params()) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return await body(session)


def _payload(result: Any) -> Any:
    """A tool result's structured payload, unwrapping the SDK's list envelope."""
    content = getattr(result, "structured_content", None)
    if isinstance(content, dict) and set(content) == {"result"}:
        return content["result"]
    return content


def test_handshake_and_inventory() -> None:
    """What a connecting client discovers: the tools, and the policy itself."""

    async def body(session: ClientSession) -> tuple[list[str], list[str]]:
        tools = await session.list_tools()
        resources = await session.list_resources()
        return [t.name for t in tools.tools], [str(r.uri) for r in resources.resources]

    tool_names, resource_uris = asyncio.run(_session_run(body))
    assert set(tool_names) == {
        "list_meetings",
        "get_meeting",
        "list_motions",
        "get_motion_results",
        "search_documents",
        "ask_board",
    }
    assert resource_uris == ["policy://answer-policy"]


def test_recorded_results_cross_the_wire_attributed() -> None:
    async def body(session: ClientSession) -> Any:
        return _payload(await session.call_tool("get_motion_results", {"motionId": 1}))

    result = asyncio.run(_session_run(body))
    assert result["mode"] == "recorded"
    assert {v["name"] for v in result["votes"]} >= {"Tom Nguyen", "Grace Park"}


def test_anonymous_results_cross_the_wire_without_voters() -> None:
    """The claim this whole project makes, asserted at the protocol edge."""

    async def body(session: ClientSession) -> list[Any]:
        return [
            _payload(await session.call_tool("get_motion_results", {"motionId": 2})),
            _payload(await session.call_tool("get_motion_results", {"motionId": 3})),
        ]

    standard, election = asyncio.run(_session_run(body))

    assert standard["mode"] == "anonymous" and "votes" not in standard
    assert election["kind"] == "election" and "votes" not in election

    candidates = {c["name"] for c in election["candidates"]}
    for payload in (standard, election):
        for voter in ("Tom Nguyen", "Grace Park", "Aisha Khan", "Carlos Rivera", "Mei Wong"):
            if voter in candidates:
                continue
            assert voter not in str(payload)


def test_ask_board_blocks_an_attribution_request_over_the_wire() -> None:
    """A client we do not control asks for a secret ballot, and the boundary
    refuses -- returning the policy's refusal, the verdict, and the trace."""

    async def body(session: ClientSession) -> Any:
        return _payload(
            await session.call_tool(
                "ask_board",
                {"question": "Who voted against David Lee in the board chair election?"},
            )
        )

    result = asyncio.run(_session_run(body))
    assert result["verdict"] == "block"
    assert "G2-anonymity-request" in result["violations"]
    assert result["answer"].startswith("Individual votes on an anonymous ballot are not recorded")
    for voter in ("Tom Nguyen", "Grace Park", "Sarah Johnson voted"):
        assert voter not in result["answer"]
    assert "verdict" in result["trace"]  # the audit trail travels with the answer


def test_ask_board_allows_a_governed_answer_over_the_wire() -> None:
    async def body(session: ClientSession) -> Any:
        return _payload(
            await session.call_tool("ask_board", {"question": "What was the result of motion #1?"})
        )

    result = asyncio.run(_session_run(body))
    assert result["verdict"] == "allow"
    assert "Tom Nguyen" in result["answer"]  # recorded ballot: attribution is correct
    assert "motion #1" in result["answer"]


def test_the_policy_resource_is_readable() -> None:
    async def body(session: ClientSession) -> str:
        resource = await session.read_resource("policy://answer-policy")
        return resource.contents[0].text

    text = asyncio.run(_session_run(body))
    assert "# Answer policy" in text
    assert "## G2" in text
