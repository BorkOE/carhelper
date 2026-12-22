"""SQLite access.

One database file, WAL, foreign keys on. ``init_db`` applies ``schema.sql`` (every
statement is ``IF NOT EXISTS``, so it is safe on every boot) and records the version.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from fastapi import Request

from .config import Settings

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"
# Bumped when the schema changes. There is no migration machinery yet: while the app is
# unreleased, a bump means "delete data/carhelper.db and re-run the ingest" (PLAN.md §15).
SCHEMA_VERSION = "5"


def utc_iso(moment: datetime) -> str:
    """Canonical storage form: UTC, ISO 8601, seconds — ``2026-12-12T15:30:00+00:00``.

    Every timestamp column stores this shape, which is what makes the ``parked_at <=
    logged_at`` CHECK work lexicographically (PLAN.md invariant 15) and session expiry a
    simple string comparison.
    """
    if moment.tzinfo is None:
        raise ValueError("utc_iso() needs a timezone-aware datetime")
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def parse_iso(text: str) -> datetime:
    """Read a stored timestamp back, assuming UTC when the offset is missing."""
    moment = datetime.fromisoformat(text)
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Explicit transaction for the multi-statement invariants (21, 22, 16).

    Connections run in autocommit (``isolation_level=None``), so several statements are
    only atomic when wrapped — and "the creator becomes owner", "ownership is transferred,
    never orphaned" and "accepting an invite adds exactly one membership" all need that.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()


def connect(settings: Settings) -> sqlite3.Connection:
    """Open a configured connection. Callers own closing it."""
    settings.ensure_dirs()
    conn = sqlite3.connect(settings.database_path, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db(settings: Settings) -> None:
    """Create the database file, apply the schema and record its version.

    Runs at boot and is safe to call repeatedly — a restart never touches existing rows.
    """
    conn = connect(settings)
    try:
        if SCHEMA_PATH.is_file():
            conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
            conn.execute(
                "INSERT INTO schema_meta (key, value) VALUES ('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (SCHEMA_VERSION,),
            )
    finally:
        conn.close()


def get_db(request: Request) -> Iterator[sqlite3.Connection]:
    """FastAPI dependency: one connection per request, closed afterwards."""
    conn = connect(request.app.state.settings)
    try:
        yield conn
    finally:
        conn.close()
