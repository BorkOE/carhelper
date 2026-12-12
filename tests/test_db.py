from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Annotated

from fastapi import Depends
from fastapi.testclient import TestClient

from carhelper.app import create_app
from carhelper.config import Settings
from carhelper.db import connect, get_db, init_db


def test_connect_creates_file_with_operational_pragmas(settings: Settings) -> None:
    conn = connect(settings)
    try:
        assert Path(settings.database_path).is_file()
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    finally:
        conn.close()


def test_row_factory_returns_named_rows(settings: Settings) -> None:
    conn = connect(settings)
    try:
        row = conn.execute("SELECT 1 AS one, 2 AS two").fetchone()
        assert isinstance(row, sqlite3.Row)
        assert row["two"] == 2
    finally:
        conn.close()


def test_ensure_database_is_idempotent(settings: Settings) -> None:
    init_db(settings)
    init_db(settings)
    conn = connect(settings)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        row = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
        assert row["value"] == "1"
    finally:
        conn.close()


def test_get_db_dependency_opens_and_closes(settings: Settings) -> None:
    app = create_app(settings)

    @app.get("/_dbcheck")
    def _dbcheck(conn: Annotated[sqlite3.Connection, Depends(get_db)]) -> dict[str, int]:
        return {"foreign_keys": conn.execute("PRAGMA foreign_keys").fetchone()[0]}

    with TestClient(app) as client:
        response = client.get("/_dbcheck")
    assert response.status_code == 200
    assert response.json() == {"foreign_keys": 1}
