"""Single-use invite links (D18, invariant 22).

A token is 32 random bytes, shown once, and **only its SHA-256 lives in the database** — the
same discipline as a session token (§3 D9), so a copy of the file leaks no working link.

Accepting is a small state machine:

* unknown, expired, revoked, or already used by somebody else -> ``GONE`` (410);
* already used by *you* -> ``OK`` (idempotent: a refresh must not be an error);
* already an active member -> ``ALREADY_MEMBER`` (409);
* otherwise -> one transaction that adds the membership and marks the token used.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from . import cars, members
from .db import transaction, utc_iso

log = logging.getLogger("carhelper.invites")

INVITE_TTL_DAYS = 14
INVITE_TOKEN_BYTES = 32


class AcceptOutcome(StrEnum):
    OK = "ok"
    ALREADY_MEMBER = "already_member"
    GONE = "gone"


@dataclass(frozen=True)
class Invite:
    id: int
    car_id: int
    role: str
    created_at: str
    expires_at: str
    created_by: int | None = None
    accepted_by: int | None = None
    accepted_at: str | None = None
    revoked_at: str | None = None


def new_token() -> str:
    return secrets.token_urlsafe(INVITE_TOKEN_BYTES)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create(
    conn: sqlite3.Connection,
    car_id: int,
    *,
    created_by: int,
    now: datetime,
    role: str = cars.ROLE_MEMBER,
    ttl_days: int = INVITE_TTL_DAYS,
) -> tuple[str, Invite]:
    """Mint an invite. The plaintext token is returned here and never stored."""
    if role not in (cars.ROLE_OWNER, cars.ROLE_MEMBER):
        raise members.MemberError(f"okänd roll: {role}")
    token = new_token()
    expires_at = now + timedelta(days=ttl_days)
    cursor = conn.execute(
        "INSERT INTO car_invites (car_id, token_hash, role, created_by, created_at, expires_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (car_id, hash_token(token), role, created_by, utc_iso(now), utc_iso(expires_at)),
    )
    invite_id = cursor.lastrowid
    assert invite_id is not None
    invite = Invite(
        id=int(invite_id),
        car_id=car_id,
        role=role,
        created_at=utc_iso(now),
        expires_at=utc_iso(expires_at),
        created_by=created_by,
    )
    log.info("invite created: car=%s by=%s role=%s", car_id, created_by, role)
    return token, invite


def find(conn: sqlite3.Connection, token: str) -> Invite | None:
    """Look an invite up by its hash. Says nothing about whether it is still usable."""
    if not token:
        return None
    row = conn.execute(
        "SELECT * FROM car_invites WHERE token_hash = ?", (hash_token(token),)
    ).fetchone()
    if row is None:
        return None
    return Invite(
        id=row["id"],
        car_id=row["car_id"],
        role=row["role"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        accepted_by=row["accepted_by"],
        accepted_at=row["accepted_at"],
        revoked_at=row["revoked_at"],
    )


def is_usable(invite: Invite, *, now: datetime) -> bool:
    return (
        invite.revoked_at is None
        and invite.accepted_at is None
        and datetime.fromisoformat(invite.expires_at) > now
    )


def accept(
    conn: sqlite3.Connection, token: str, *, user_id: int, now: datetime
) -> tuple[AcceptOutcome, Invite | None]:
    """Add ``user_id`` to the invite's car, or explain why not."""
    invite = find(conn, token)
    if invite is None:
        return AcceptOutcome.GONE, None

    if invite.accepted_by == user_id:
        return AcceptOutcome.OK, invite  # idempotent: the same person clicking twice
    if not is_usable(invite, now=now):
        return AcceptOutcome.GONE, invite

    car = cars.get(conn, invite.car_id)
    if car is None or car.is_archived:
        return AcceptOutcome.GONE, invite
    if cars.role_of(conn, invite.car_id, user_id) is not None:
        return AcceptOutcome.ALREADY_MEMBER, invite

    with transaction(conn):
        members.add(conn, invite.car_id, user_id, added_by=invite.created_by, now=now)
        if invite.role == cars.ROLE_OWNER:
            # "Invite someone as the new owner": they join, then ownership moves — inside
            # the same transaction, so the car is never ownerless (invariant 21).
            members.promote_owner(conn, invite.car_id, user_id)
        conn.execute(
            "UPDATE car_invites SET accepted_by = ?, accepted_at = ? WHERE id = ?",
            (user_id, utc_iso(now), invite.id),
        )
    log.info("invite accepted: car=%s user=%s", invite.car_id, user_id)
    return AcceptOutcome.OK, invite


def revoke(conn: sqlite3.Connection, invite_id: int, *, now: datetime) -> None:
    conn.execute(
        "UPDATE car_invites SET revoked_at = ? WHERE id = ? AND accepted_at IS NULL",
        (utc_iso(now), invite_id),
    )


__all__ = [
    "INVITE_TTL_DAYS",
    "AcceptOutcome",
    "Invite",
    "accept",
    "create",
    "find",
    "hash_token",
    "is_usable",
    "new_token",
    "revoke",
]
