"""Read-only access to the board database.

Read-only is enforced by the connection itself -- `mode=ro` in the URI plus
`PRAGMA query_only` -- not by convention or code review. This module owns the
connection and nothing else; every statement lives in `tools.py`, where it can
be audited next to the tool that runs it.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from boardroom.config import DB_PATH


class DatabaseUnavailableError(RuntimeError):
    """The board database is missing or could not be opened read-only."""


def connect(path: Path | None = None) -> sqlite3.Connection:
    """Open the board database read-only.

    Args:
        path: Database file. Defaults to `config.DB_PATH`.

    Returns:
        A connection with `sqlite3.Row` rows that rejects every write.

    Raises:
        DatabaseUnavailableError: The file is missing or SQLite refused to open it.
    """
    target = (path or DB_PATH).resolve()
    if not target.is_file():
        raise DatabaseUnavailableError(
            f"board database not found at {target}; copy it from the boardwalk repo"
        )
    try:
        conn = sqlite3.connect(f"{target.as_uri()}?mode=ro", uri=True)
    except sqlite3.Error as err:  # corrupt file, bad permissions, locked, ...
        raise DatabaseUnavailableError(f"could not open {target} read-only: {err}") from err

    conn.row_factory = sqlite3.Row
    # Belt and braces: mode=ro already blocks writes, but query_only also blocks
    # them for any connection handed to us by a caller or a test.
    conn.execute("PRAGMA query_only = ON")
    return conn
