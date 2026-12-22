"""Public share links for a car's parking position.

A share link is a capability URL: anyone holding it can see the car's current position on a
map, with no account. The token is short enough to paste into a chat (12 URL-safe chars) and
only its SHA-256 lives in the database, like invites and sessions — a copy of the file leaks
no working link.

Unlike an invite, a share link can be opened any number of times and by any number of
people. It ends when its ``expires_at`` passes (``NULL`` means unlimited) or when a member
revokes it; an archived car answers 404 as well.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import cars
from .db import utc_iso

log = logging.getLogger("carhelper.shares")

SHARE_TOKEN_BYTES = 9  # 12 URL-safe characters, e.g. gG5K9hm3G3r
MAX_SHARE_DAYS = 3650


@dataclass(frozen=True)
class Share:
    id: int
    car_id: int
    created_by: int | None
    created_at: str
    expires_at: str | None
    revoked_at: str | None = None


def new_token() -> str:
    return secrets.token_urlsafe(SHARE_TOKEN_BYTES)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create(
    conn: sqlite3.Connection,
    car_id: int,
    *,
    created_by: int,
    now: datetime,
    expires_at: datetime | None = None,
) -> tuple[str, Share]:
    """Mint a share link. The plaintext token is returned here and never stored."""
    token = new_token()
    stored_expiry = utc_iso(expires_at) if expires_at is not None else None
    cursor = conn.execute(
        "INSERT INTO car_shares (car_id, token_hash, created_by, created_at, expires_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (car_id, hash_token(token), created_by, utc_iso(now), stored_expiry),
    )
    share_id = cursor.lastrowid
    assert share_id is not None
    share = Share(
        id=int(share_id),
        car_id=car_id,
        created_by=created_by,
        created_at=utc_iso(now),
        expires_at=stored_expiry,
    )
    log.info("share created: car=%s by=%s expires=%s", car_id, created_by, stored_expiry)
    return token, share


def create_days(
    conn: sqlite3.Connection,
    car_id: int,
    *,
    created_by: int,
    now: datetime,
    days: int | None,
) -> tuple[str, Share]:
    """``days=None`` means unlimited; otherwise the link expires that many days from now."""
    if days is not None and not (1 <= days <= MAX_SHARE_DAYS):
        raise ValueError(f"Giltighetstiden måste vara 1–{MAX_SHARE_DAYS} dagar.")
    expires_at = now + timedelta(days=days) if days is not None else None
    return create(conn, car_id, created_by=created_by, now=now, expires_at=expires_at)


def find(conn: sqlite3.Connection, token: str) -> Share | None:
    """Look a share up by its hash. Says nothing about whether it is still usable."""
    if not token:
        return None
    row = conn.execute(
        "SELECT * FROM car_shares WHERE token_hash = ?", (hash_token(token),)
    ).fetchone()
    if row is None:
        return None
    return Share(
        id=row["id"],
        car_id=row["car_id"],
        created_by=row["created_by"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        revoked_at=row["revoked_at"],
    )


def is_usable(share: Share, *, car: cars.Car | None, now: datetime) -> bool:
    if share.revoked_at is not None:
        return False
    if car is None or car.is_archived:
        return False
    return not (share.expires_at is not None and datetime.fromisoformat(share.expires_at) <= now)


def list_for_car(conn: sqlite3.Connection, car_id: int) -> list[Share]:
    rows = conn.execute(
        "SELECT * FROM car_shares WHERE car_id = ? ORDER BY id DESC", (car_id,)
    ).fetchall()
    return [
        Share(
            id=row["id"],
            car_id=row["car_id"],
            created_by=row["created_by"],
            created_at=row["created_at"],
            expires_at=row["expires_at"],
            revoked_at=row["revoked_at"],
        )
        for row in rows
    ]


def revoke(conn: sqlite3.Connection, share_id: int, *, car_id: int, now: datetime) -> None:
    conn.execute(
        "UPDATE car_shares SET revoked_at = ? WHERE id = ? AND car_id = ? AND revoked_at IS NULL",
        (utc_iso(now), share_id, car_id),
    )


__all__ = [
    "MAX_SHARE_DAYS",
    "SHARE_TOKEN_BYTES",
    "Share",
    "create",
    "create_days",
    "find",
    "hash_token",
    "is_usable",
    "list_for_car",
    "new_token",
    "revoke",
]
