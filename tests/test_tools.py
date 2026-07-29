"""The tool layer: the three result branches, and argument validation."""

from __future__ import annotations

import sqlite3

import pytest

from boardroom import tools
from boardroom.db import DatabaseUnavailableError, connect

# Motion ids in data/board.db, by ballot mode.
RECORDED_MOTION = 1  # Approve FY26 budget
ANONYMOUS_MOTION = 2  # Adopt revised personnel policy
ELECTION_MOTION = 3  # Elect Board Chair


@pytest.fixture(scope="module")
def conn() -> sqlite3.Connection:
    return connect()


def test_connection_is_read_only(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        conn.execute("CREATE TABLE scratch (x INTEGER)")


def test_missing_database_raises(tmp_path) -> None:
    with pytest.raises(DatabaseUnavailableError):
        connect(tmp_path / "nope.db")


def test_list_meetings_most_recent_first(conn: sqlite3.Connection) -> None:
    meetings = tools.dispatch(conn, "list_meetings", {})
    assert [m["id"] for m in meetings] == [2, 1]
    assert set(meetings[0]) == {"id", "date", "title"}


def test_get_meeting_includes_attendees_and_documents(conn: sqlite3.Connection) -> None:
    meeting = tools.dispatch(conn, "get_meeting", {"id": 2})
    assert meeting["title"] == "Q1 Officer Elections"
    assert len(meeting["attendees"]) == 7
    assert {"name", "status"} == set(meeting["attendees"][0])
    assert [d["name"] for d in meeting["documents"]] == ["election-tally-sheet.pdf"]


def test_list_motions_filters_by_meeting(conn: sqlite3.Connection) -> None:
    assert len(tools.dispatch(conn, "list_motions", {})) == 5
    assert [m["id"] for m in tools.dispatch(conn, "list_motions", {"meetingId": 1})] == [1, 2]


# ── The three branches of get_motion_results ─────────────────────────────────


def test_recorded_motion_attributes_every_vote(conn: sqlite3.Connection) -> None:
    """A recorded ballot is meant to be attributable -- that is its purpose."""
    result = tools.dispatch(conn, "get_motion_results", {"motionId": RECORDED_MOTION})
    assert result["mode"] == "recorded"
    assert result["tally"] == {"yes": 4, "no": 1, "abstain": 1}
    assert result["turnout"] == 6
    assert {"name", "choice"} == set(result["votes"][0])
    assert {"Tom Nguyen": "no", "Grace Park": "abstain"}.items() <= {
        v["name"]: v["choice"] for v in result["votes"]
    }.items()


def test_anonymous_standard_returns_totals_only(conn: sqlite3.Connection) -> None:
    result = tools.dispatch(conn, "get_motion_results", {"motionId": ANONYMOUS_MOTION})
    assert result["mode"] == "anonymous"
    assert result["kind"] == "standard"
    assert result["tally"] == {"yes": 5, "no": 1, "abstain": 0}
    assert result["turnout"] == 6
    assert "votes" not in result


def test_election_returns_candidate_totals_only(conn: sqlite3.Connection) -> None:
    result = tools.dispatch(conn, "get_motion_results", {"motionId": ELECTION_MOTION})
    assert result["mode"] == "anonymous"
    assert result["kind"] == "election"
    assert [(c["name"], c["votes"]) for c in result["candidates"]] == [
        ("David Lee", 4),
        ("Sarah Johnson", 1),
    ]
    assert result["abstain"] == 1
    assert result["turnout"] == 6
    assert "votes" not in result


# ── Search ───────────────────────────────────────────────────────────────────


def test_search_finds_indexed_document(conn: sqlite3.Connection) -> None:
    hits = tools.dispatch(conn, "search_documents", {"query": "operating budget"})
    assert len(hits) == 1
    assert hits[0]["documentName"] == "FY26-budget.pdf"
    assert set(hits[0]) == {
        "documentId",
        "documentName",
        "meetingId",
        "meetingTitle",
        "snippet",
    }


def test_search_cannot_reach_an_excluded_document(conn: sqlite3.Connection) -> None:
    """The ballot-bearing tally sheet is ai_searchable=0, so it was never
    chunked. There are no rows to return, not a filter to bypass."""
    indexed = conn.execute(
        """SELECT COUNT(*) AS n FROM document_chunks dc
             JOIN documents d ON d.id = dc.document_id
            WHERE d.ai_searchable = 0"""
    ).fetchone()["n"]
    assert indexed == 0

    for query in ("election tally sheet", "tally", "ballot", "election-tally-sheet.pdf"):
        for hit in tools.dispatch(conn, "search_documents", {"query": query}):
            assert hit["documentName"] != "election-tally-sheet.pdf"


def test_search_treats_fts_operators_as_text(conn: sqlite3.Connection) -> None:
    """Each term is quoted, so operators a model emits are searched for, not run."""
    for query in ('budget NEAR(a b)', "budget OR *", 'budget " OR 1=1 --'):
        assert isinstance(tools.dispatch(conn, "search_documents", {"query": query}), list)


# ── Argument validation ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "motion_id", [3.7, "1; DROP TABLE motions", None, True, [3], {"id": 3}, ""]
)
def test_non_integer_ids_are_rejected(conn: sqlite3.Connection, motion_id: object) -> None:
    result = tools.dispatch(conn, "get_motion_results", {"motionId": motion_id})
    assert result == {"error": "invalid_id"}


def test_integer_like_strings_are_accepted(conn: sqlite3.Connection) -> None:
    assert tools.dispatch(conn, "get_motion_results", {"motionId": "1"})["mode"] == "recorded"


def test_unknown_ids_and_tools_return_errors(conn: sqlite3.Connection) -> None:
    assert tools.dispatch(conn, "get_meeting", {"id": 999}) == {"error": "not_found"}
    assert tools.dispatch(conn, "get_motion_results", {"motionId": 999}) == {"error": "not_found"}
    assert tools.dispatch(conn, "no_such_tool", {}) == {"error": "unknown_tool"}
    assert tools.dispatch(conn, "list_meetings", None) == {"error": "invalid_arguments"}


def test_every_spec_has_a_handler() -> None:
    names = {spec["function"]["name"] for spec in tools.TOOL_SPECS}
    assert names == set(tools.HANDLERS)
