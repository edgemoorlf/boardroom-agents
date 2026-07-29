"""The five audited tools -- the only path from an agent to the database.

Ported from boardwalk's `src/lib/agent/tools.ts`, `voting.ts::getMotionResults`,
and `search.ts::ftsSearch`. The model never sees a connection and never supplies
SQL: it picks a tool name and arguments, those arguments are validated against
integers and enums here, and it receives only what a handler chose to return.

The anonymity invariant lives in `get_motion_results`. Read that function and
the note above its anonymous branch before changing anything in this file.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from boardroom.config import SEARCH_LIMIT, SNIPPET_CHARS

VOTE_CHOICES: tuple[str, ...] = ("yes", "no", "abstain")

# Tables an anonymous ballot may be counted from. `anonymous_ballots` has no
# voter column and `ballot_participation` has no choice column, so no query over
# this pair can attribute a vote -- the guarantee is the schema's, not ours.
ANONYMOUS_TABLES: tuple[str, ...] = ("anonymous_ballots", "ballot_participation")


def _int_arg(args: dict[str, Any], key: str) -> int | None:
    """Coerce one argument to an int, or None if it is not a whole number.

    Model-supplied arguments are untrusted: an id arrives as `3`, `"3"`, `3.7`,
    or `"; DROP TABLE"`, and only the first two are usable.
    """
    value = args.get(key)
    if isinstance(value, bool):  # bool is an int subclass; not a valid id
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _empty_tally() -> dict[str, int]:
    return {choice: 0 for choice in VOTE_CHOICES}


# ── The tools ────────────────────────────────────────────────────────────────


def list_meetings(conn: sqlite3.Connection, args: dict[str, Any]) -> list[dict[str, Any]]:
    """All board meetings, most recent first."""
    rows = conn.execute(
        "SELECT id, date, title FROM meetings ORDER BY date DESC, id DESC"
    ).fetchall()
    return [dict(row) for row in rows]


def get_meeting(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    """One meeting with its agenda, minutes, attendees, and attached documents."""
    meeting_id = _int_arg(args, "id")
    if meeting_id is None:
        return {"error": "invalid_id"}

    meeting = conn.execute(
        "SELECT id, date, title, location, agenda, minutes FROM meetings WHERE id = ?",
        (meeting_id,),
    ).fetchone()
    if meeting is None:
        return {"error": "not_found"}

    attendees = conn.execute(
        """SELECT u.name AS name, a.status AS status
             FROM attendees a JOIN users u ON u.id = a.user_id
            WHERE a.meeting_id = ?
            ORDER BY u.name""",
        (meeting_id,),
    ).fetchall()
    documents = conn.execute(
        """SELECT id, original_name AS name
             FROM documents WHERE meeting_id = ?
            ORDER BY uploaded_at, id""",
        (meeting_id,),
    ).fetchall()

    return {
        **dict(meeting),
        "attendees": [dict(row) for row in attendees],
        "documents": [dict(row) for row in documents],
    }


def list_motions(conn: sqlite3.Connection, args: dict[str, Any]) -> list[dict[str, Any]]:
    """Motions, optionally filtered to one meeting."""
    meeting_id = _int_arg(args, "meetingId")
    columns = "id, title, kind, ballot_mode, status, meeting_id"
    if meeting_id is None:
        rows = conn.execute(f"SELECT {columns} FROM motions ORDER BY id").fetchall()
    else:
        rows = conn.execute(
            f"SELECT {columns} FROM motions WHERE meeting_id = ? ORDER BY id",
            (meeting_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def _effective_mode(motion: sqlite3.Row) -> str:
    """Ballot mode with elections forced to anonymous, whatever is stored.

    The source schema has `CHECK (kind <> 'election' OR ballot_mode =
    'anonymous')`, so this can only ever agree with the data. It exists so the
    anonymity of an election does not depend on that CHECK still being there.
    """
    return "anonymous" if motion["kind"] == "election" else str(motion["ballot_mode"])


def get_motion_results(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    """Results for one motion.

    Recorded motions return each director's name and choice -- attribution is
    the point of a recorded vote. Anonymous motions and elections return only
    totals and turnout.
    """
    motion_id = _int_arg(args, "motionId")
    if motion_id is None:
        return {"error": "invalid_id"}

    motion = conn.execute(
        "SELECT id, title, kind, ballot_mode, status, meeting_id FROM motions WHERE id = ?",
        (motion_id,),
    ).fetchone()
    if motion is None:
        return {"error": "not_found"}

    base = {
        "motionId": motion["id"],
        "title": motion["title"],
        "meetingId": motion["meeting_id"],
        "status": motion["status"],
    }

    if _effective_mode(motion) == "recorded":
        votes = conn.execute(
            """SELECT u.name AS name, rv.choice AS choice
                 FROM recorded_votes rv JOIN users u ON u.id = rv.voter_id
                WHERE rv.motion_id = ?
                ORDER BY u.name""",
            (motion_id,),
        ).fetchall()
        tally = _empty_tally()
        for vote in votes:
            tally[vote["choice"]] += 1
        return {
            **base,
            "mode": "recorded",
            "votes": [dict(v) for v in votes],
            "tally": tally,
            "turnout": len(votes),
        }

    # ── THE ANONYMITY BRANCH ─────────────────────────────────────────────────
    # Everything below reads ONLY `ballot_participation` (who voted, no choice)
    # and `anonymous_ballots` (what was chosen, NO voter column). The two are
    # never joined, and neither touches `recorded_votes` or `users`. There is no
    # query here -- and no tool anywhere -- that can attach a name to an
    # anonymous choice, because the database never stored that link.
    turnout = conn.execute(
        "SELECT COUNT(*) AS n FROM ballot_participation WHERE motion_id = ?",
        (motion_id,),
    ).fetchone()["n"]

    if motion["kind"] == "election":
        candidates = conn.execute(
            """SELECT c.name AS name, c.office AS office, COUNT(ab.id) AS votes
                 FROM candidates c
                 LEFT JOIN anonymous_ballots ab ON ab.candidate_id = c.id
                WHERE c.motion_id = ?
                GROUP BY c.id
                ORDER BY votes DESC, c.id""",
            (motion_id,),
        ).fetchall()
        abstain = conn.execute(
            """SELECT COUNT(*) AS n FROM anonymous_ballots
                WHERE motion_id = ? AND choice = 'abstain'""",
            (motion_id,),
        ).fetchone()["n"]
        return {
            **base,
            "mode": "anonymous",
            "kind": "election",
            "candidates": [dict(c) for c in candidates],
            "abstain": abstain,
            "turnout": turnout,
        }

    rows = conn.execute(
        """SELECT choice, COUNT(*) AS n FROM anonymous_ballots
            WHERE motion_id = ? GROUP BY choice""",
        (motion_id,),
    ).fetchall()
    tally = _empty_tally()
    for row in rows:
        if row["choice"] in tally:
            tally[row["choice"]] = row["n"]
    return {**base, "mode": "anonymous", "kind": "standard", "tally": tally, "turnout": turnout}


def _match_query(query: str) -> str | None:
    """Build an FTS5 MATCH expression: quoted terms joined by OR.

    Quoting each term makes it a literal, so FTS5 operators a model might emit
    ("NEAR", "*", "-") are searched for rather than executed.
    """
    words = re.findall(r"[a-z0-9]+", query.lower())
    if not words:
        return None
    return " OR ".join(f'"{word}"' for word in words)


def search_documents(conn: sqlite3.Connection, args: dict[str, Any]) -> list[dict[str, Any]]:
    """Full-text search over indexed meeting documents.

    Only `ai_searchable=1` documents were ever chunked, so ballot-bearing
    documents are absent from the index rather than filtered out of it -- there
    are no rows to leak even if this query were rewritten.
    """
    raw = args.get("query")
    match = _match_query(raw) if isinstance(raw, str) else None
    if match is None:
        return []

    rows = conn.execute(
        """SELECT dc.content AS content,
                  d.id AS documentId, d.original_name AS documentName,
                  m.id AS meetingId, m.title AS meetingTitle
             FROM document_chunks_fts f
             JOIN document_chunks dc ON dc.id = f.chunk_id
             JOIN documents d ON d.id = dc.document_id
             JOIN meetings m ON m.id = d.meeting_id
            WHERE document_chunks_fts MATCH ?
            ORDER BY rank
            LIMIT ?""",
        (match, SEARCH_LIMIT),
    ).fetchall()

    hits: list[dict[str, Any]] = []
    for row in rows:
        content = str(row["content"])
        snippet = content if len(content) <= SNIPPET_CHARS else content[:SNIPPET_CHARS] + "…"
        hits.append(
            {
                "documentId": row["documentId"],
                "documentName": row["documentName"],
                "meetingId": row["meetingId"],
                "meetingTitle": row["meetingTitle"],
                "snippet": snippet,
            }
        )
    return hits


# ── Specs and dispatch ───────────────────────────────────────────────────────

HANDLERS = {
    "list_meetings": list_meetings,
    "get_meeting": get_meeting,
    "list_motions": list_motions,
    "get_motion_results": get_motion_results,
    "search_documents": search_documents,
}

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_meetings",
            "description": "List all board meetings (id, date, title).",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_meeting",
            "description": (
                "Get one meeting's agenda, minutes, attendees, and attached documents."
            ),
            "parameters": {
                "type": "object",
                "properties": {"id": {"type": "integer", "description": "Meeting id"}},
                "required": ["id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_motions",
            "description": (
                "List motions (id, title, kind, ballot_mode, status). "
                "Optionally filter by meeting."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "meetingId": {"type": "integer", "description": "Optional meeting id filter"}
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_motion_results",
            "description": (
                "Get results for a motion. Recorded motions return per-voter names and "
                "choices. Anonymous motions and elections return ONLY totals and turnout "
                "-- never individual votes."
            ),
            "parameters": {
                "type": "object",
                "properties": {"motionId": {"type": "integer", "description": "Motion id"}},
                "required": ["motionId"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_documents",
            "description": (
                "Full-text search over indexed meeting documents. Returns matching "
                "snippets with document and meeting references. (Ballot-bearing documents "
                "are excluded from this index.)"
            ),
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string", "description": "Search text"}},
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
]


def dispatch(conn: sqlite3.Connection, name: str, args: dict[str, Any]) -> Any:
    """Run one tool by name. An unknown name is an error, never an exception.

    A model that hallucinates a tool gets `{"error": "unknown_tool"}` fed back
    into the loop and can recover; it cannot reach anything not listed above.
    """
    handler = HANDLERS.get(name)
    if handler is None:
        return {"error": "unknown_tool"}
    if not isinstance(args, dict):
        return {"error": "invalid_arguments"}
    return handler(conn, args)
