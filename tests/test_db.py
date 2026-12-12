from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Annotated

import pytest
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
        assert row["value"] == "2"
    finally:
        conn.close()


def test_parkings_rejects_a_parking_logged_in_the_future(settings: Settings) -> None:
    """Invariant 15, enforced by the schema rather than by a service-layer check."""
    init_db(settings)
    conn = connect(settings)
    insert = (
        "INSERT INTO parkings (car_id, lat, lon, accuracy_m, position_source, time_source, "
        "parked_at, logged_at, logged_by, deadline_state, deadline_reason, deadline_confidence, "
        "deadline_computed_at) VALUES (1, 55.602857, 12.977609, 8.0, ?, ?, ?, ?, 1, 'OK', 'x', "
        "'confirmed', '2026-12-12T10:00:00+00:00')"
    )
    try:
        conn.execute(
            "INSERT INTO users (id, username, display_name, password_hash, created_at) "
            "VALUES (1, 'oskar', 'Oskar', 'x', '2026-12-12T09:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO cars (id, name, created_at) "
            "VALUES (1, 'Bilen', '2026-12-12T09:00:00+00:00')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                insert,
                ("gps", "user", "2026-12-13T10:00:00+00:00", "2026-12-12T10:00:00+00:00"),
            )
        # A retroactively logged parking (parked in the past) is fine.
        conn.execute(
            insert,
            ("pin", "user", "2026-12-11T18:00:00+00:00", "2026-12-12T10:00:00+00:00"),
        )
        row = conn.execute(
            "SELECT position_source, time_source FROM parkings ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert (row["position_source"], row["time_source"]) == ("pin", "user")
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
