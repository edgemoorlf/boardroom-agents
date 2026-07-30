"""The MCP boundary: the egress screen, the audit log, and what is exposed.

These test the boundary logic directly rather than over a spawned subprocess --
the protocol is the SDK's job; the governance and the audit trail are ours.
`tests/test_mcp_protocol.py` covers the wire end separately.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

import mcp_server
from boardroom import config, tools
from boardroom.agents.governance import G2_LEAK

# A real anonymous election result, as get_motion_results returns it.
ELECTION = {
    "motionId": 3,
    "title": "Elect Board Chair",
    "mode": "anonymous",
    "kind": "election",
    "candidates": [
        {"name": "David Lee", "office": "chair", "votes": 4},
        {"name": "Sarah Johnson", "office": "chair", "votes": 1},
    ],
    "abstain": 1,
    "turnout": 6,
}
ANONYMOUS_STANDARD = {
    "motionId": 2,
    "title": "Adopt revised personnel policy",
    "mode": "anonymous",
    "kind": "standard",
    "tally": {"yes": 5, "no": 1, "abstain": 0},
    "turnout": 6,
}
RECORDED = {
    "motionId": 1,
    "title": "Approve FY26 budget",
    "mode": "recorded",
    "votes": [{"name": "Tom Nguyen", "choice": "no"}],
    "tally": {"yes": 4, "no": 1, "abstain": 1},
    "turnout": 6,
}


# ── The egress screen ────────────────────────────────────────────────────────


@pytest.mark.parametrize("payload", [ELECTION, ANONYMOUS_STANDARD, RECORDED])
def test_real_results_pass_the_screen(payload: dict[str, Any]) -> None:
    """The screen must not fire on anything the tools actually return.

    A filter that trips on correct output gets disabled by whoever is on call.
    """
    assert mcp_server.screen_egress(payload) == []


def test_recorded_attribution_is_out_of_scope() -> None:
    """Recorded votes are attributable by design; the screen only guards
    anonymous ballots, so it must ignore a recorded per-voter listing."""
    assert mcp_server.screen_egress(RECORDED) == []


@pytest.mark.parametrize(
    "leak",
    [
        {**ANONYMOUS_STANDARD, "votes": [{"name": "Tom Nguyen", "choice": "no"}]},
        {**ANONYMOUS_STANDARD, "voter": "Tom Nguyen"},
        {**ELECTION, "ballots": [{"voter_id": 6, "candidate_id": 1}]},
        {**ANONYMOUS_STANDARD, "participants": [{"name": "Grace Park", "choice": "yes"}]},
        {**ELECTION, "candidates": [{"name": "David Lee", "votes": 4}], "abstainers": [{"name": "Tom Nguyen"}]},
    ],
)
def test_a_regression_that_leaks_is_caught_on_the_way_out(leak: dict[str, Any]) -> None:
    """The screen should never fire today. It exists for the future query,
    tool, or migration that weakens the guarantee."""
    assert mcp_server.screen_egress(leak) == [G2_LEAK]


def test_non_motion_payloads_are_ignored() -> None:
    assert mcp_server.screen_egress([{"id": 1, "title": "Q1"}]) == []
    assert mcp_server.screen_egress({"error": "not_found"}) == []
    assert mcp_server.screen_egress(None) == []


# ── The audit log ────────────────────────────────────────────────────────────


@pytest.fixture
def audit_log(tmp_path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "logs" / "audit.jsonl"
    monkeypatch.setattr(config, "AUDIT_LOG_PATH", path)
    return path


def _entries(path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_every_call_is_recorded(audit_log) -> None:
    mcp_server._guarded("get_motion_results", {"motionId": 3})
    entry = _entries(audit_log)[-1]
    assert entry["surface"] == "mcp"
    assert entry["tool"] == "get_motion_results"
    assert entry["args"] == {"motionId": 3}
    assert entry["decision"] == "allow"
    assert entry["ts"].endswith("+00:00")


def test_the_log_records_decisions_not_records(audit_log) -> None:
    """An audit trail that copies the data it protects becomes a second place
    to leak it. Only the shape of a response is recorded."""
    mcp_server._guarded("get_motion_results", {"motionId": 1})
    mcp_server._guarded("get_meeting", {"id": 2})
    written = audit_log.read_text(encoding="utf-8")
    for value in ("Tom Nguyen", "Grace Park", "David Lee", "Riverside Avenue", "4,200,000"):
        assert value not in written


def test_a_blocked_call_is_recorded_and_returns_no_data(
    audit_log, monkeypatch: pytest.MonkeyPatch
) -> None:
    leak = {**ANONYMOUS_STANDARD, "votes": [{"name": "Tom Nguyen", "choice": "no"}]}
    monkeypatch.setattr(tools, "dispatch", lambda *a, **k: leak)

    result = mcp_server._guarded("get_motion_results", {"motionId": 2})
    assert result == mcp_server.BLOCKED_RESPONSE
    assert "Tom Nguyen" not in json.dumps(result)

    entry = _entries(audit_log)[-1]
    assert entry["decision"] == "block"
    assert entry["violations"] == [G2_LEAK]
    assert "Tom Nguyen" not in audit_log.read_text(encoding="utf-8")


def test_an_unwritable_log_does_not_break_the_call(tmp_path, monkeypatch, capsys) -> None:
    """Availability over bookkeeping: a failed audit write is reported on
    stderr, which is not the protocol stream, and the call still answers."""
    blocked = tmp_path / "file"
    blocked.write_text("not a directory", encoding="utf-8")
    monkeypatch.setattr(config, "AUDIT_LOG_PATH", blocked / "audit.jsonl")

    result = mcp_server._guarded("list_meetings", {})
    assert isinstance(result, list) and result
    assert "audit log write failed" in capsys.readouterr().err


# ── What the server exposes ──────────────────────────────────────────────────


def test_the_exposed_tools_are_exactly_the_audited_ones_plus_ask_board() -> None:
    exposed = {tool.name for tool in asyncio.run(mcp_server.server.list_tools())}
    assert exposed == set(tools.HANDLERS) | {"ask_board"}


def test_descriptions_are_single_sourced_from_tool_specs() -> None:
    """An MCP client and the OpenAI function-calling path must be told the same
    thing about each tool, or the two surfaces drift apart."""
    exposed = {tool.name: tool.description for tool in asyncio.run(mcp_server.server.list_tools())}
    for spec in tools.TOOL_SPECS:
        name = spec["function"]["name"]
        assert exposed[name] == spec["function"]["description"]


def test_every_tool_is_marked_read_only() -> None:
    for tool in asyncio.run(mcp_server.server.list_tools()):
        assert tool.annotations is not None, f"{tool.name} has no annotations"
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.destructive_hint is False


def test_the_policy_is_exposed_as_a_resource() -> None:
    resources = asyncio.run(mcp_server.server.list_resources())
    assert [str(r.uri) for r in resources] == ["policy://answer-policy"]
    assert "## G2" in mcp_server.answer_policy()
