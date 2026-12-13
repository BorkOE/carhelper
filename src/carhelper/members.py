"""Membership: who belongs to a car and as what (D18, invariants 20, 21, 25).

Two rules shape the code:

* **exactly one active owner** — the partial unique index ``ux_car_single_owner`` makes it
  impossible to *have* two, and :func:`transfer_owner` moves it by demoting then promoting
  inside one transaction, so it is also impossible to have none;
* **leaving is soft** — a revoked row keeps ``added_at`` and is resurrected by
  :func:`add`, so re-inviting somebody does not trip ``UNIQUE (car_id, user_id)`` and their
  earlier history still points at a real membership.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime

from . import cars
from .db import transaction, utc_iso

log = logging.getLogger("carhelper.members")


class MemberError(ValueError):
    """Membership changes the caller may not make, with Swedish text for the UI."""


class NotAMember(MemberError):
    pass


class LastOwner(MemberError):
    """Invariant 21: the last owner can only leave in the same action that names a new one."""


def add(
    conn: sqlite3.Connection,
    car_id: int,
    user_id: int,
    *,
    added_by: int | None,
    now: datetime,
    role: str = cars.ROLE_MEMBER,
) -> None:
    """Add or re-activate one membership. Idempotent for an already active member.

    ``role='owner'`` is only used by the bootstrap path (``create_car``); promoting an
    existing member goes through :func:`transfer_owner`, which handles the old owner.
    """
    if role not in (cars.ROLE_OWNER, cars.ROLE_MEMBER):
        raise MemberError(f"okänd roll: {role}")
    existing = conn.execute(
        "SELECT id, revoked_at FROM car_members WHERE car_id = ? AND user_id = ?",
        (car_id, user_id),
    ).fetchone()
    if existing is None:
        conn.execute(
            "INSERT INTO car_members (car_id, user_id, role, added_by, added_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (car_id, user_id, role, added_by, utc_iso(now)),
        )
        return
    if existing["revoked_at"] is None:
        return  # already a member; accepting a second invite is not an error
    conn.execute(
        "UPDATE car_members SET role = ?, added_by = ?, added_at = ?, revoked_at = NULL"
        " WHERE id = ?",
        (role, added_by, utc_iso(now), existing["id"]),
    )


def revoke(
    conn: sqlite3.Connection,
    car_id: int,
    user_id: int,
    *,
    actor_id: int | None,
    now: datetime,
) -> None:
    """Remove a member, refusing to leave the car without an owner (invariant 21)."""
    role = cars.role_of(conn, car_id, user_id)
    if role is None:
        raise NotAMember("Personen är inte medlem i den här bilen.")
    if role == cars.ROLE_OWNER and cars.count_active_owners(conn, car_id) <= 1:
        raise LastOwner("Ägaren kan inte tas bort utan att en ny ägare utses först.")
    conn.execute(
        "UPDATE car_members SET revoked_at = ? WHERE car_id = ? AND user_id = ?"
        " AND revoked_at IS NULL",
        (utc_iso(now), car_id, user_id),
    )
    log.info("member removed: car=%s user=%s by=%s", car_id, user_id, actor_id)


def promote_owner(conn: sqlite3.Connection, car_id: int, user_id: int) -> None:
    """Make ``user_id`` the owner and demote whoever held it.

    The caller owns the transaction: doing this outside one would momentarily leave the car
    without an owner if the second statement failed (invariant 21).
    """
    conn.execute(
        "UPDATE car_members SET role = 'member'"
        " WHERE car_id = ? AND role = 'owner' AND revoked_at IS NULL AND user_id != ?",
        (car_id, user_id),
    )
    conn.execute(
        "UPDATE car_members SET role = 'owner'"
        " WHERE car_id = ? AND user_id = ? AND revoked_at IS NULL",
        (car_id, user_id),
    )


def transfer_owner(
    conn: sqlite3.Connection,
    car_id: int,
    new_owner_id: int,
    *,
    actor_id: int | None,
    now: datetime,
) -> None:
    """Hand ownership to an active member in one transaction."""
    if cars.role_of(conn, car_id, new_owner_id) is None:
        raise NotAMember("Personen är inte medlem i den här bilen.")
    with transaction(conn):
        promote_owner(conn, car_id, new_owner_id)
    log.info("ownership transferred: car=%s to=%s by=%s", car_id, new_owner_id, actor_id)


__all__ = [
    "LastOwner",
    "MemberError",
    "NotAMember",
    "add",
    "promote_owner",
    "revoke",
    "transfer_owner",
]
