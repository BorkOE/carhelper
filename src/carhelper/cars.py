"""Cars: the row, its members, and which car a page is showing (D18, invariants 20–23).

The permit, the parking state and the 7-day clock belong to the **car**, not the user (D4),
so this module is the root of every car-scoped route in a later phase.

Reading rules that matter here:

* membership is a soft state — ``car_members.revoked_at`` — because invariant 25 keeps the
  history of someone who left;
* a car has exactly one active owner and the database enforces it (``ux_car_single_owner``),
  so ownership moves by demoting then promoting inside one transaction;
* an archived car disappears from the picker but stays readable for its members.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime

from .db import transaction, utc_iso
from .rules import normalize_area_codes

log = logging.getLogger("carhelper.cars")

MAX_NAME_LENGTH = 60
MAX_PLATE_LENGTH = 12
PERMIT_DAYS_RANGE = (1, 30)
DEFAULT_PERMIT_MAX_DAYS = 7  # the schema's default and settings.permit_max_days (§9.1)

ROLE_OWNER = "owner"
ROLE_MEMBER = "member"


class CarError(ValueError):
    """Bad car input, with a message that is safe to show a user."""


class InvalidCar(CarError):
    pass


@dataclass(frozen=True)
class Car:
    id: int
    name: str
    plate: str | None
    permit_area: str | None
    permit_max_days: int
    created_at: str | None = None
    archived_at: str | None = None

    @property
    def is_archived(self) -> bool:
        return bool(self.archived_at)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Car:
        return cls(
            id=row["id"],
            name=row["name"],
            plate=row["plate"],
            permit_area=row["permit_area"],
            permit_max_days=row["permit_max_days"],
            created_at=row["created_at"],
            archived_at=row["archived_at"],
        )


@dataclass(frozen=True)
class CarSummary:
    """A car as the picker shows it: the row plus *my* role and the open parking."""

    car: Car
    role: str
    open_parking_id: int | None = None

    @property
    def is_owner(self) -> bool:
        return self.role == ROLE_OWNER


@dataclass(frozen=True)
class Member:
    user_id: int
    username: str
    display_name: str
    role: str
    added_at: str | None = None
    is_disabled: bool = False

    @property
    def is_owner(self) -> bool:
        return self.role == ROLE_OWNER


# --- validation ---------------------------------------------------------------------


def check_name(raw: str) -> str:
    name = (raw or "").strip()
    if not name:
        raise InvalidCar("Bilen behöver ett namn.")
    if len(name) > MAX_NAME_LENGTH:
        raise InvalidCar(f"Namnet får vara högst {MAX_NAME_LENGTH} tecken.")
    return name


def check_plate(raw: str | None) -> str | None:
    """Empty means "no plate recorded"; anything else is upper-cased and space-collapsed."""
    plate = " ".join((raw or "").split()).upper()
    if not plate:
        return None
    if len(plate) > MAX_PLATE_LENGTH:
        raise InvalidCar("Registreringsnumret är för långt.")
    return plate


def check_permit_area(raw: str | None) -> str | None:
    """``gk-z`` / ``GK Z`` / ``Boende-12`` -> the canonical code, or ``None`` for no permit."""
    text = (raw or "").strip()
    if not text:
        return None
    codes = normalize_area_codes(text)
    if len(codes) == 1:
        return codes[0]
    raise InvalidCar("Boendekoden ska se ut som GK-Z eller Boende-12.")


def check_permit_days(raw: int | str | None) -> int:
    try:
        days = int(raw) if raw not in (None, "") else DEFAULT_PERMIT_MAX_DAYS
    except (TypeError, ValueError) as exc:
        raise InvalidCar("Antal dygn måste vara ett heltal.") from exc
    low, high = PERMIT_DAYS_RANGE
    if not (low <= days <= high):
        raise InvalidCar(f"Antal dygn måste vara mellan {low} och {high}.")
    return days


# --- reads -------------------------------------------------------------------------


def get(conn: sqlite3.Connection, car_id: int) -> Car | None:
    row = conn.execute("SELECT * FROM cars WHERE id = ?", (car_id,)).fetchone()
    return Car.from_row(row) if row else None


def role_of(conn: sqlite3.Connection, car_id: int, user_id: int) -> str | None:
    """The user's active role on this car, or ``None`` — the one question every route asks."""
    row = conn.execute(
        "SELECT role FROM car_members WHERE car_id = ? AND user_id = ? AND revoked_at IS NULL",
        (car_id, user_id),
    ).fetchone()
    return None if row is None else row["role"]


def list_for_user(
    conn: sqlite3.Connection, user_id: int, *, include_archived: bool = False
) -> list[CarSummary]:
    """The cars this user may see, active ones first, then by name."""
    rows = conn.execute(
        "SELECT c.*, m.role AS member_role,"
        " (SELECT p.id FROM parkings p WHERE p.car_id = c.id AND p.ended_at IS NULL)"
        "   AS open_parking_id"
        " FROM cars c"
        " JOIN car_members m ON m.car_id = c.id AND m.user_id = ? AND m.revoked_at IS NULL"
        " WHERE ? = 1 OR c.archived_at IS NULL"
        " ORDER BY c.archived_at IS NOT NULL, c.name COLLATE NOCASE",
        (user_id, int(include_archived)),
    ).fetchall()
    return [
        CarSummary(
            car=Car.from_row(row),
            role=row["member_role"],
            open_parking_id=row["open_parking_id"],
        )
        for row in rows
    ]


def members(conn: sqlite3.Connection, car_id: int) -> list[Member]:
    rows = conn.execute(
        "SELECT m.user_id, m.role, m.added_at, u.username, u.display_name, u.disabled_at"
        " FROM car_members m JOIN users u ON u.id = m.user_id"
        " WHERE m.car_id = ? AND m.revoked_at IS NULL"
        " ORDER BY m.role = 'member', u.display_name COLLATE NOCASE",
        (car_id,),
    ).fetchall()
    return [
        Member(
            user_id=row["user_id"],
            username=row["username"],
            display_name=row["display_name"],
            role=row["role"],
            added_at=row["added_at"],
            is_disabled=bool(row["disabled_at"]),
        )
        for row in rows
    ]


def count_active_owners(conn: sqlite3.Connection, car_id: int) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM car_members"
        " WHERE car_id = ? AND role = 'owner' AND revoked_at IS NULL",
        (car_id,),
    ).fetchone()
    return int(row["n"])


def selected(conn: sqlite3.Connection, user_id: int, cookie_value: str | None) -> Car | None:
    """Which car a page is about: the cookie if it is still mine, else my first car.

    The cookie is a convenience the server never trusts — every render re-checks it against
    ``car_members`` (§7.1), so a tampered or stale value just falls back.
    """
    try:
        car_id = int(cookie_value) if cookie_value else None
    except ValueError:
        car_id = None
    if car_id is not None:
        car = get(conn, car_id)
        if car is not None and not car.is_archived and role_of(conn, car_id, user_id):
            return car
    summaries = list_for_user(conn, user_id)
    return summaries[0].car if summaries else None


# --- writes ------------------------------------------------------------------------


def create(
    conn: sqlite3.Connection,
    *,
    name: str,
    owner_id: int,
    now: datetime,
    plate: str | None = None,
    permit_area: str | None = None,
    permit_max_days: int | str | None = None,
) -> Car:
    """Create a car and make ``owner_id`` its owner — one transaction, never an orphan."""
    clean_name = check_name(name)
    with transaction(conn):
        cursor = conn.execute(
            "INSERT INTO cars (name, plate, permit_area, permit_max_days, created_at, created_by)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                clean_name,
                check_plate(plate),
                check_permit_area(permit_area),
                check_permit_days(permit_max_days),
                utc_iso(now),
                owner_id,
            ),
        )
        car_id = cursor.lastrowid
        assert car_id is not None
        conn.execute(
            "INSERT INTO car_members (car_id, user_id, role, added_by, added_at)"
            " VALUES (?, ?, 'owner', ?, ?)",
            (car_id, owner_id, owner_id, utc_iso(now)),
        )
    car = get(conn, int(car_id))
    assert car is not None
    log.info("car created: %s (id=%s, owner=%s)", car.name, car.id, owner_id)
    return car


def update(
    conn: sqlite3.Connection,
    car_id: int,
    *,
    name: str | None = None,
    plate: str | None = None,
    permit_area: str | None = None,
    permit_max_days: int | str | None = None,
) -> Car:
    """Change the settings the owner controls. Omitted fields are left alone."""
    car = get(conn, car_id)
    if car is None:
        raise InvalidCar("Bilen finns inte.")
    conn.execute(
        "UPDATE cars SET name = ?, plate = ?, permit_area = ?, permit_max_days = ? WHERE id = ?",
        (
            check_name(name) if name is not None else car.name,
            check_plate(plate) if plate is not None else car.plate,
            check_permit_area(permit_area) if permit_area is not None else car.permit_area,
            check_permit_days(permit_max_days)
            if permit_max_days is not None
            else car.permit_max_days,
            car_id,
        ),
    )
    updated = get(conn, car_id)
    assert updated is not None
    return updated


def archive(conn: sqlite3.Connection, car_id: int, *, now: datetime) -> Car:
    """Hide the car from the picker; its members keep their history (invariant 25's spirit)."""
    conn.execute(
        "UPDATE cars SET archived_at = COALESCE(archived_at, ?) WHERE id = ?",
        (utc_iso(now), car_id),
    )
    car = get(conn, car_id)
    if car is None:
        raise InvalidCar("Bilen finns inte.")
    log.info("car archived: id=%s", car_id)
    return car


__all__ = [
    "ROLE_MEMBER",
    "ROLE_OWNER",
    "Car",
    "CarError",
    "CarSummary",
    "InvalidCar",
    "Member",
    "archive",
    "check_name",
    "check_permit_area",
    "check_permit_days",
    "check_plate",
    "count_active_owners",
    "create",
    "get",
    "list_for_user",
    "members",
    "role_of",
    "selected",
    "update",
]
