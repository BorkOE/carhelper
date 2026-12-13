"""Feedback from the two people who use this, to the one who maintains it (§7.6).

The schema has no category column and later phases do not add tables (§12), so the "vad gäller
det?" answer travels as a prefix in the body — ``[Fel] Knappen gör inget``. That keeps the
inbox readable, keeps the category searchable, and costs no migration; :func:`parse` splits it
back out for the page.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime

from .db import utc_iso

MAX_BODY_LENGTH = 4000
MAX_PAGE_LENGTH = 200
MIN_BODY_LENGTH = 3

CATEGORIES = ("Idé", "Fel", "Annat")
DEFAULT_CATEGORY = "Annat"


class FeedbackError(ValueError):
    """Input the user can fix, with Swedish text."""


@dataclass(frozen=True)
class Feedback:
    id: int
    user_id: int | None
    body: str
    page: str | None
    user_agent: str | None
    app_version: str | None
    created_at: str
    resolved_at: str | None
    author_name: str | None = None

    @property
    def category(self) -> str:
        return parse(self.body)[0]

    @property
    def text(self) -> str:
        return parse(self.body)[1]

    @property
    def is_open(self) -> bool:
        return self.resolved_at is None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Feedback:
        keys = row.keys()
        return cls(
            id=row["id"],
            user_id=row["user_id"],
            body=row["body"],
            page=row["page"],
            user_agent=row["user_agent"],
            app_version=row["app_version"],
            created_at=row["created_at"],
            resolved_at=row["resolved_at"],
            author_name=row["author_name"] if "author_name" in keys else None,
        )


def parse(body: str) -> tuple[str, str]:
    """``[Fel] text`` -> ``("Fel", "text")``; a body without a prefix is ``Annat``."""
    if body.startswith("[") and "]" in body:
        head, _, rest = body.partition("]")
        category = head[1:].strip()
        if category in CATEGORIES:
            return category, rest.strip()
    return DEFAULT_CATEGORY, body


def create(
    conn: sqlite3.Connection,
    *,
    user_id: int | None,
    body: str,
    page: str | None,
    user_agent: str | None,
    app_version: str | None,
    now: datetime,
    category: str | None = None,
) -> Feedback:
    text = (body or "").strip()
    if len(text) < MIN_BODY_LENGTH:
        raise FeedbackError("Skriv några ord först.")
    if len(text) > MAX_BODY_LENGTH:
        raise FeedbackError(f"Max {MAX_BODY_LENGTH} tecken.")

    label = category if category in CATEGORIES else DEFAULT_CATEGORY
    stored = f"[{label}] {text}"
    conn.execute(
        "INSERT INTO feedback (user_id, body, page, user_agent, app_version, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            user_id,
            stored,
            (page or "")[:MAX_PAGE_LENGTH] or None,
            (user_agent or "")[:300] or None,
            app_version,
            utc_iso(now),
        ),
    )
    created_id = conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
    row = conn.execute("SELECT * FROM feedback WHERE id = ?", (created_id,)).fetchone()
    return Feedback.from_row(row)


def list_all(
    conn: sqlite3.Connection, *, only_open: bool = False, limit: int = 200
) -> list[Feedback]:
    """Newest first, unresolved before resolved — the inbox's reading order."""
    sql = (
        "SELECT f.*, u.display_name AS author_name FROM feedback f"
        " LEFT JOIN users u ON u.id = f.user_id"
    )
    if only_open:
        sql += " WHERE f.resolved_at IS NULL"
    sql += " ORDER BY (f.resolved_at IS NOT NULL), f.created_at DESC LIMIT ?"
    return [Feedback.from_row(row) for row in conn.execute(sql, (limit,)).fetchall()]


def get(conn: sqlite3.Connection, feedback_id: int) -> Feedback | None:
    row = conn.execute(
        "SELECT f.*, u.display_name AS author_name FROM feedback f"
        " LEFT JOIN users u ON u.id = f.user_id WHERE f.id = ?",
        (feedback_id,),
    ).fetchone()
    return Feedback.from_row(row) if row else None


def resolve(
    conn: sqlite3.Connection, feedback_id: int, *, now: datetime, resolved: bool = True
) -> Feedback:
    cursor = conn.execute(
        "UPDATE feedback SET resolved_at = ? WHERE id = ?",
        (utc_iso(now) if resolved else None, feedback_id),
    )
    if cursor.rowcount != 1:
        raise FeedbackError("Feedbacken finns inte.")
    updated = get(conn, feedback_id)
    assert updated is not None
    return updated


def open_count(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) AS n FROM feedback WHERE resolved_at IS NULL").fetchone()
    return int(row["n"])


def latest_open(conn: sqlite3.Connection, *, limit: int = 3) -> list[Feedback]:
    return list_all(conn, only_open=True, limit=limit)


__all__ = [
    "CATEGORIES",
    "MAX_BODY_LENGTH",
    "Feedback",
    "FeedbackError",
    "create",
    "get",
    "latest_open",
    "list_all",
    "open_count",
    "parse",
    "resolve",
]
