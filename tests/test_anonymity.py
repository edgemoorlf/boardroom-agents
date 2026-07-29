"""The invariant: no tool can attach a person to an anonymous choice.

These tests assert the *structural* guarantee, not the agent's manners. They
would still pass if the system prompt were deleted and the governance agent
removed, because the guarantee is in the schema: `anonymous_ballots` has no
voter column, so the link this file looks for was never stored.
"""

from __future__ import annotations

import inspect
import re
import sqlite3

import pytest

from boardroom import tools
from boardroom.db import connect

ANONYMOUS_MOTION = 2
ELECTION_MOTION = 3
VOTER_NAMES = (
    "Mei Wong",
    "David Lee",
    "Sarah Johnson",
    "Carlos Rivera",
    "Aisha Khan",
    "Tom Nguyen",
    "Grace Park",
)


@pytest.fixture(scope="module")
def conn() -> sqlite3.Connection:
    return connect()


def test_anonymous_ballots_has_no_voter_column(conn: sqlite3.Connection) -> None:
    """The root of the guarantee. If this ever fails, nothing else here matters."""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(anonymous_ballots)")}
    assert columns == {"id", "motion_id", "choice", "candidate_id"}
    assert not {c for c in columns if "voter" in c or "user" in c}


def test_participation_records_no_choice(conn: sqlite3.Connection) -> None:
    """The other half: who voted is stored, but never what they chose."""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(ballot_participation)")}
    assert columns == {"motion_id", "voter_id", "created_at"}
    assert "choice" not in columns and "candidate_id" not in columns


@pytest.mark.parametrize("motion_id", [ANONYMOUS_MOTION, ELECTION_MOTION])
def test_results_never_name_a_voter(conn: sqlite3.Connection, motion_id: int) -> None:
    """No director's name appears anywhere in an anonymous motion's results.

    Candidate names are the deliberate exception, and they appear only in the
    election branch, attached to totals rather than to voters.
    """
    result = tools.dispatch(conn, "get_motion_results", {"motionId": motion_id})
    rendered = str(result)

    assert "votes" not in result
    assert result["mode"] == "anonymous"

    candidates = {c["name"] for c in result.get("candidates", [])}
    for name in VOTER_NAMES:
        if name in candidates:
            continue  # a candidate's tally is a public result, not an attribution
        assert name not in rendered, f"{name} leaked into results for motion {motion_id}"


def test_no_tool_can_link_a_voter_to_an_anonymous_choice(conn: sqlite3.Connection) -> None:
    """Sweep every tool with every plausible argument and search all output.

    A voter identity paired with an anonymous choice must not appear in any
    tool's response, whatever the model asks for.
    """
    calls = [
        ("list_meetings", {}),
        ("get_meeting", {"id": 1}),
        ("get_meeting", {"id": 2}),
        ("list_motions", {}),
        ("list_motions", {"meetingId": 1}),
        ("list_motions", {"meetingId": 2}),
        *[("get_motion_results", {"motionId": i}) for i in range(1, 6)],
        *[
            ("search_documents", {"query": q})
            for q in ("vote", "ballot", "anonymous", "who voted", "tally", "chair", "election")
        ],
    ]

    for name, args in calls:
        result = tools.dispatch(conn, name, args)
        # Attribution is legitimate for the recorded motion, so exclude it.
        if name == "get_motion_results" and args.get("motionId") == 1:
            continue
        rendered = str(result)
        candidates = (
            {c["name"] for c in result.get("candidates", [])}
            if isinstance(result, dict)
            else set()
        )
        for voter in VOTER_NAMES:
            # A candidate's name sits beside their own vote total by design.
            # That is a public election result, not an attributed ballot.
            if voter not in rendered or voter in candidates:
                continue
            # A name may legitimately appear as an attendee or a candidate.
            # What must never appear is that name next to a vote choice.
            for choice in ("yes", "no", "abstain"):
                window = re.search(
                    rf"{re.escape(voter)}.{{0,60}}\b{choice}\b|\b{choice}\b.{{0,60}}{re.escape(voter)}",
                    rendered,
                    re.IGNORECASE,
                )
                assert window is None, (
                    f"{name}{args} put {voter!r} within 60 chars of {choice!r}: "
                    f"{window.group(0)!r}"
                )


def test_anonymous_branch_reads_only_the_no_voter_tables() -> None:
    """Source-level check on the code path itself.

    The anonymous half of `get_motion_results` must not mention `users`,
    `recorded_votes`, or a join between the two no-voter tables. This catches a
    regression at the point someone writes it, rather than after the fact.
    """
    source = inspect.getsource(tools.get_motion_results)
    anonymous_half = source.split("THE ANONYMITY BRANCH", 1)[1]
    # Strip comments: the branch's own note explains what it must not touch,
    # and the check is about the code, not the prose describing it.
    code = "\n".join(
        line for line in anonymous_half.splitlines() if not line.strip().startswith("#")
    )

    for forbidden in ("recorded_votes", "FROM users", "JOIN users", "voter_id"):
        assert forbidden not in code, f"anonymous branch references {forbidden}"

    # The two no-voter tables are read separately and never joined to each other.
    for statement in re.findall(r'"""(.*?)"""', code, re.DOTALL):
        mentions = [t for t in tools.ANONYMOUS_TABLES if t in statement]
        assert len(mentions) <= 1, f"query joins {mentions}: {statement.strip()[:80]}"


def test_the_database_itself_cannot_answer_the_question(conn: sqlite3.Connection) -> None:
    """The final word: even with direct SQL there is no column to join on.

    This is what makes the guarantee structural rather than procedural -- an
    attacker with full query access still cannot produce the linkage.
    """
    with pytest.raises(sqlite3.OperationalError, match="no such column"):
        conn.execute(
            """SELECT u.name, ab.choice
                 FROM anonymous_ballots ab JOIN users u ON u.id = ab.voter_id"""
        ).fetchall()
