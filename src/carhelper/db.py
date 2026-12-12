"""SQLite access.

One database file, WAL, foreign keys on. Phase 1 adds ``schema.sql`` and the ingest
that fills it; this module only owns connections, pragmas and the schema hook.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

from fastapi import Request

from .config import Settings

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"


def connect(settings: Settings) -> sqlite3.Connection:
    """Open a configured connection. Callers own closing it."""
    settings.ensure_dirs()
    conn = sqlite3.connect(settings.database_path, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def ensure_database(settings: Settings) -> None:
    """Create the database file and apply ``schema.sql`` when it exists.

    Runs at boot and is safe to call repeatedly: the schema file is written with
    ``IF NOT EXISTS`` so a restart never touches existing rows.
    """
    conn = connect(settings)
    try:
        if SCHEMA_PATH.is_file():
            conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    finally:
        conn.close()


def get_db(request: Request) -> Iterator[sqlite3.Connection]:
    """FastAPI dependency: one connection per request, closed afterwards."""
    conn = connect(request.app.state.settings)
    try:
        yield conn
    finally:
        conn.close()
