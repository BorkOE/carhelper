"""Logging, ending and describing a parking (§7.4, §9.3, §9.4, §9.5; R16/D17).

This is where the pieces meet: a position, a chosen kerb, the geodata around that kerb, the
car's permit and the deadline engine. The rules that shape the code:

* **the rule set is a snapshot** (D5) — ``parking_rules`` rows are written at logging time,
  so the user can later see what the app believed then;
* **one open parking per car** (invariant 1) — a new parking closes the open one **at the new
  ``parked_at``**, in the same transaction, and a time before the open parking's start is a
  409 carrying both timestamps (invariant 16);
* **confidence is honest** (§9.3) — a tapped kerb is ``confirmed``; "vet inte" takes every
  rule within ``GEO_CONSERVATIVE_RADIUS_M`` and is ``conservative``;
* **backdating is first class** (invariant 19) — a parking logged for two days ago still gets
  its deadline, and the card says the time is already up.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import cars, geo, notifications, sv
from .cars import Car
from .config import Settings
from .db import parse_iso, transaction, utc_iso
from .deadlines import KIND_MILJO, Deadline, DeadlineState, compute
from .notify.messages import reason_label
from .rules import Ban, ban_active, parse_bans_from_text

log = logging.getLogger("carhelper.parkings")

CONFIDENCE_CONFIRMED = "confirmed"
CONFIDENCE_CONSERVATIVE = "conservative"

END_MOVED = "moved"
END_SUPERSEDED = "superseded"
END_WRONG = "wrong"

# A chosen time this close to "now" is "now": a datetime input has minute resolution, so
# picking the current minute must not brand the parking as retroactive (D17's chips are for
# time the user actually had to remember).
NOW_TOLERANCE = timedelta(minutes=2)

# A position logged this long before "now" starts nagging the user (§7.3 staleness line).
STALE_AFTER_HOURS = 72


class ParkingError(ValueError):
    """Input the user can fix, with Swedish text."""


class InTheFuture(ParkingError):
    """Invariant 15: a parking cannot be logged for a moment that has not happened."""


class BeforeOpenParking(ParkingError):
    """Invariant 16: the new parking may not start before the open one did."""

    def __init__(self, message: str, *, parked_at: datetime, open_parked_at: datetime) -> None:
        super().__init__(message)
        self.parked_at = parked_at
        self.open_parked_at = open_parked_at


class AfterNextParking(ParkingError):
    """The corrected time would land after the parking that came next."""

    def __init__(self, message: str, *, following: datetime) -> None:
        super().__init__(message)
        self.following = following


class UnknownParking(ParkingError):
    pass


@dataclass(frozen=True)
class Parking:
    id: int
    car_id: int
    lat: float
    lon: float
    accuracy_m: float | None
    position_source: str
    time_source: str
    parked_at: str
    logged_at: str
    logged_by: int
    note: str | None
    address_label: str | None
    section_gid: int | None
    in_permit_area: bool
    deadline_at: str | None
    deadline_state: str
    deadline_reason: str
    deadline_confidence: str
    deadline_computed_at: str
    ended_at: str | None
    ended_by: int | None
    ended_reason: str | None

    @property
    def is_open(self) -> bool:
        return self.ended_at is None

    @property
    def is_retro(self) -> bool:
        return self.time_source == "user"

    @property
    def is_pinned(self) -> bool:
        return self.position_source == "pin"

    @property
    def parked(self) -> datetime:
        return parse_iso(self.parked_at)

    @property
    def deadline(self) -> datetime | None:
        return parse_iso(self.deadline_at) if self.deadline_at else None

    @property
    def logged(self) -> datetime:
        return parse_iso(self.logged_at)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Parking:
        return cls(
            id=row["id"],
            car_id=row["car_id"],
            lat=row["lat"],
            lon=row["lon"],
            accuracy_m=row["accuracy_m"],
            position_source=row["position_source"],
            time_source=row["time_source"],
            parked_at=row["parked_at"],
            logged_at=row["logged_at"],
            logged_by=row["logged_by"],
            note=row["note"],
            address_label=row["address_label"],
            section_gid=row["section_gid"],
            in_permit_area=bool(row["in_permit_area"]),
            deadline_at=row["deadline_at"],
            deadline_state=row["deadline_state"],
            deadline_reason=row["deadline_reason"],
            deadline_confidence=row["deadline_confidence"],
            deadline_computed_at=row["deadline_computed_at"],
            ended_at=row["ended_at"],
            ended_by=row["ended_by"],
            ended_reason=row["ended_reason"],
        )

    def as_json(self, *, tz=None) -> dict[str, object]:
        """The shape §10 promises, with local-time strings for the UI."""
        payload: dict[str, object] = {
            "id": self.id,
            "car_id": self.car_id,
            "lat": self.lat,
            "lon": self.lon,
            "accuracy_m": self.accuracy_m,
            "position_source": self.position_source,
            "time_source": self.time_source,
            "parked_at": self.parked_at,
            "logged_at": self.logged_at,
            "deadline_at": self.deadline_at,
            "deadline_state": self.deadline_state,
            "deadline_reason": self.deadline_reason,
            "deadline_confidence": self.deadline_confidence,
            "section_gid": self.section_gid,
            "in_permit_area": self.in_permit_area,
            "note": self.note,
            "ended_at": self.ended_at,
            "ended_reason": self.ended_reason,
        }
        if tz is not None:
            payload["parked_at_local"] = sv.datetime_short(self.parked.astimezone(tz))
            payload["deadline_at_local"] = (
                sv.datetime_short(self.deadline.astimezone(tz)) if self.deadline else None
            )
        return payload


@dataclass(frozen=True)
class RuleRow:
    kind: str
    rule_gid: int | None
    distance_m: float | None
    detail: str
    confirmed: bool


@dataclass(frozen=True)
class Selection:
    """Which miljöparkering rules the user's answer commits us to."""

    hits: tuple[geo.MiljoHit, ...]
    confidence: str


# --- rule-set selection (§9.3) ------------------------------------------------------


def select_rule_set(
    nearby: geo.Nearby,
    chosen_gids: tuple[int, ...] | list[int] = (),
    *,
    settings: Settings,
) -> Selection:
    """Confirmed = the tapped curb (+ anything within 4 m of it); else the 12 m union."""
    chosen = {int(gid) for gid in chosen_gids}
    if chosen:
        hits = tuple(
            hit
            for hit in nearby.miljo
            if hit.gid in chosen or hit.distance_m <= settings.geo_confirm_same_curb_m
        )
        return Selection(hits=hits, confidence=CONFIDENCE_CONFIRMED)
    hits = tuple(
        hit for hit in nearby.miljo if hit.distance_m <= settings.geo_conservative_radius_m
    )
    return Selection(hits=hits, confidence=CONFIDENCE_CONSERVATIVE)


def detect_permit(
    nearby: geo.Nearby, car: Car, *, section_gid: int | None = None
) -> tuple[bool, int | None]:
    """Is the car standing in a bay that carries *its* permit code (D4)?

    Returns ``(in_permit_area, section_gid)``. A section the user explicitly tapped wins:
    if it does not carry the car's code, the car has no permit there even when a neighbouring
    section does.
    """
    if not car.permit_area:
        return False, section_gid
    if section_gid is not None:
        chosen = next((hit for hit in nearby.sections if hit.gid == section_gid), None)
        if chosen is not None:
            return car.permit_area in chosen.area_codes, chosen.gid
    for hit in nearby.sections:  # already sorted by distance
        if car.permit_area in hit.area_codes:
            return True, hit.gid
    return False, section_gid


def _bans(hits: tuple[geo.MiljoHit, ...]) -> tuple[Ban, ...]:
    bans: list[Ban] = []
    for hit in hits:
        ban = Ban(hit.day, hit.start_hour, hit.end_hour)
        if ban not in bans:
            bans.append(ban)
    return tuple(bans)


@dataclass(frozen=True)
class Evaluation:
    """Everything the geodata says about one position at one time."""

    selection: Selection
    in_permit: bool
    section_gid: int | None
    deadline: Deadline


def evaluate(
    conn: sqlite3.Connection,
    car: Car,
    *,
    lat: float,
    lon: float,
    parked_at: datetime,
    settings: Settings,
    chosen_gids: tuple[int, ...] | list[int] = (),
    section_gid: int | None = None,
) -> Evaluation:
    """Rules around the position, the car's permit, and the deadline that follows.

    ``parked_at`` is UTC; the engine is fed local time (§9.1 — a sign says 08:00, not 08:00
    UTC). Shared by :func:`log_parking` and :func:`correct` so a correction computes exactly
    what a fresh logging would.
    """
    local_parked = parked_at.astimezone(settings.tz)
    nearby = geo.nearby(
        conn,
        lon,
        lat,
        miljo_radius_m=settings.geo_miljo_radius_m,
        section_radius_m=settings.geo_section_radius_m,
        now=local_parked,
    )
    selection = select_rule_set(nearby, chosen_gids, settings=settings)
    in_permit, detected_section = detect_permit(nearby, car, section_gid=section_gid)
    permit_days = car.permit_max_days if in_permit else 0
    deadline = compute(local_parked, _bans(selection.hits), permit_days)
    if deadline.at is not None and deadline.at < parked_at:  # pragma: no cover - engine guard
        raise ParkingError("deadline-kalkylen gav en tid före parkeringen.")
    return Evaluation(
        selection=selection, in_permit=in_permit, section_gid=detected_section, deadline=deadline
    )


# --- writes -------------------------------------------------------------------------


def _event(
    conn: sqlite3.Connection,
    *,
    kind: str,
    now: datetime,
    user_id: int | None,
    car_id: int | None,
    parking_id: int | None,
    detail: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO events (at, user_id, car_id, parking_id, kind, detail)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (utc_iso(now), user_id, car_id, parking_id, kind, detail),
    )


def open_parking(conn: sqlite3.Connection, car_id: int) -> Parking | None:
    row = conn.execute(
        "SELECT * FROM parkings WHERE car_id = ? AND ended_at IS NULL", (car_id,)
    ).fetchone()
    return Parking.from_row(row) if row else None


def get(conn: sqlite3.Connection, parking_id: int) -> Parking | None:
    row = conn.execute("SELECT * FROM parkings WHERE id = ?", (parking_id,)).fetchone()
    return Parking.from_row(row) if row else None


def rules_of(conn: sqlite3.Connection, parking_id: int) -> list[RuleRow]:
    rows = conn.execute(
        "SELECT * FROM parking_rules WHERE parking_id = ? ORDER BY kind, distance_m, rule_gid",
        (parking_id,),
    ).fetchall()
    return [
        RuleRow(
            kind=row["kind"],
            rule_gid=row["rule_gid"],
            distance_m=row["distance_m"],
            detail=row["detail"],
            confirmed=bool(row["confirmed"]),
        )
        for row in rows
    ]


def log_parking(
    conn: sqlite3.Connection,
    *,
    car: Car,
    user_id: int,
    lat: float,
    lon: float,
    position_source: str,
    parked_at: datetime,
    logged_at: datetime,
    settings: Settings,
    accuracy_m: float | None = None,
    note: str | None = None,
    section_gid: int | None = None,
    chosen_gids: tuple[int, ...] | list[int] = (),
) -> Parking:
    """Record "the car is here", close the previous parking and compute the deadline."""
    if position_source not in {"gps", "pin"}:
        raise ParkingError("position_source måste vara 'gps' eller 'pin'.")
    if parked_at > logged_at:
        raise InTheFuture("Tiden ligger i framtiden — en parkering kan inte loggas i förväg.")
    if logged_at - parked_at <= NOW_TOLERANCE:
        parked_at = logged_at  # "now" is "now": keep the two stamps identical
    time_source = "now" if parked_at == logged_at else "user"

    evaluation = evaluate(
        conn,
        car,
        lat=lat,
        lon=lon,
        parked_at=parked_at,
        settings=settings,
        chosen_gids=chosen_gids,
        section_gid=section_gid,
    )
    selection = evaluation.selection
    detected_section = evaluation.section_gid
    deadline = evaluation.deadline
    permit_days = car.permit_max_days if evaluation.in_permit else 0

    previous = open_parking(conn, car.id)
    if previous is not None and parked_at < previous.parked:
        opened = sv.datetime_short(previous.parked.astimezone(settings.tz))
        raise BeforeOpenParking(
            "Tiden ligger före den parkering som redan är öppen."
            f" Öppen parkering började {opened}.",
            parked_at=parked_at,
            open_parked_at=previous.parked,
        )

    with transaction(conn):
        if previous is not None:
            conn.execute(
                "UPDATE parkings SET ended_at = ?, ended_by = ?, ended_reason = ? WHERE id = ?",
                (utc_iso(parked_at), user_id, END_SUPERSEDED, previous.id),
            )
            _event(
                conn,
                kind="parking_superseded",
                now=logged_at,
                user_id=user_id,
                car_id=car.id,
                parking_id=previous.id,
                detail=f"stängd {utc_iso(parked_at)}",
            )
            notifications.cancel_for_parking(conn, previous.id, now=parked_at)

        cursor = conn.execute(
            "INSERT INTO parkings (car_id, lat, lon, accuracy_m, position_source, time_source,"
            " parked_at, logged_at, logged_by, note, section_gid, in_permit_area, deadline_at,"
            " deadline_state, deadline_reason, deadline_confidence, deadline_computed_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                car.id,
                lat,
                lon,
                accuracy_m,
                position_source,
                time_source,
                utc_iso(parked_at),
                utc_iso(logged_at),
                user_id,
                (note or "").strip() or None,
                detected_section,
                int(evaluation.in_permit),
                utc_iso(deadline.at) if deadline.at else None,
                str(deadline.state),
                deadline.reason,
                selection.confidence,
                utc_iso(logged_at),
            ),
        )
        parking_id = cursor.lastrowid
        assert parking_id is not None

        for hit in selection.hits:
            conn.execute(
                "INSERT OR IGNORE INTO parking_rules"
                " (parking_id, kind, rule_gid, distance_m, detail, confirmed)"
                " VALUES (?, 'miljo', ?, ?, ?, ?)",
                (
                    parking_id,
                    hit.gid,
                    hit.distance_m,
                    hit.text,
                    int(selection.confidence == CONFIDENCE_CONFIRMED),
                ),
            )
        if permit_days > 0:
            conn.execute(
                "INSERT OR IGNORE INTO parking_rules"
                " (parking_id, kind, rule_gid, distance_m, detail, confirmed)"
                " VALUES (?, 'permit', NULL, NULL, ?, 1)",
                (parking_id, f"Boendeparkering {car.permit_area}, {permit_days} dygn"),
            )

        _event(
            conn,
            kind="parking_logged",
            now=logged_at,
            user_id=user_id,
            car_id=car.id,
            parking_id=int(parking_id),
            detail=f"{position_source}/{utc_iso(parked_at)}",
        )
        # §9.6: the reminders are part of logging, in the same transaction — a parking
        # without its warnings is a deadline nobody hears about.
        notifications.sync_for_parking(
            conn,
            parking_id=int(parking_id),
            car_id=car.id,
            deadline=deadline,
            logged_at=logged_at,
            now=logged_at,
            settings=settings,
        )

    parked = get(conn, int(parking_id))
    assert parked is not None
    log.info(
        "parking logged: car=%s id=%s at=%s state=%s (%s)",
        car.id,
        parked.id,
        parked.parked_at,
        parked.deadline_state,
        parked.deadline_confidence,
    )
    return parked


def end_parking(
    conn: sqlite3.Connection,
    parking_id: int,
    *,
    user_id: int,
    reason: str,
    now: datetime,
) -> Parking:
    """Close a parking (``moved`` or ``wrong``) and cancel whatever has not been sent."""
    if reason not in {END_MOVED, END_WRONG}:
        raise ParkingError("Anledningen måste vara 'moved' eller 'wrong'.")
    parking = get(conn, parking_id)
    if parking is None:
        raise UnknownParking("Parkeringen finns inte.")
    if not parking.is_open:
        raise ParkingError("Parkeringen är redan avslutad.")
    with transaction(conn):
        conn.execute(
            "UPDATE parkings SET ended_at = ?, ended_by = ?, ended_reason = ? WHERE id = ?",
            (utc_iso(now), user_id, reason, parking_id),
        )
        _event(
            conn,
            kind="parking_ended",
            now=now,
            user_id=user_id,
            car_id=parking.car_id,
            parking_id=parking_id,
            detail=reason,
        )
        notifications.cancel_for_parking(conn, parking_id, now=now)
    ended = get(conn, parking_id)
    assert ended is not None
    return ended


MANUAL_PREFIX = "ändrad för hand"


def correct(
    conn: sqlite3.Connection,
    parking_id: int,
    *,
    actor_id: int,
    now: datetime,
    comment: str,
    settings: Settings,
    parked_at: datetime | None = None,
    lat: float | None = None,
    lon: float | None = None,
    deadline_at: datetime | None = None,
    section_gid: int | None = None,
    chosen_gids: tuple[int, ...] | list[int] | None = None,
) -> Parking:
    """The escape hatch (§7.7): fix a wrong pin, a wrong time, or a wrong deadline.

    Every correction carries a comment and writes a ``parking_corrected`` event holding the
    before/after of each field — the snapshot is what the user saw, so changing it without a
    trace would be rewriting history. Invariant 16 still holds after the correction: the new
    start may not fall before the parking that came before, nor after the one that came
    after, and never in the future.
    """
    parking = get(conn, parking_id)
    if parking is None:
        raise UnknownParking("Parkeringen finns inte.")
    car = cars.get(conn, parking.car_id)
    if car is None:  # pragma: no cover - FK
        raise UnknownParking("Bilen finns inte.")
    text = (comment or "").strip()
    if len(text) < 3:
        raise ParkingError("Skriv en kommentar som förklarar rättelsen.")

    new_parked = parked_at or parking.parked
    if new_parked > now:
        raise InTheFuture("Tiden ligger i framtiden — en parkering kan inte loggas i förväg.")

    bounds = conn.execute(
        "SELECT"
        " (SELECT MAX(parked_at) FROM parkings WHERE car_id = ? AND id <> ? AND parked_at < ?)"
        "   AS previous,"
        " (SELECT MIN(parked_at) FROM parkings WHERE car_id = ? AND id <> ? AND parked_at > ?)"
        "   AS following",
        (car.id, parking_id, parking.parked_at, car.id, parking_id, parking.parked_at),
    ).fetchone()
    previous = bounds["previous"]
    following = bounds["following"]
    if previous and new_parked < parse_iso(previous):
        raise BeforeOpenParking(
            "Tiden ligger före parkeringen innan ("
            f"{sv.datetime_short(parse_iso(previous).astimezone(settings.tz))}).",
            parked_at=new_parked,
            open_parked_at=parse_iso(previous),
        )
    if following and new_parked > parse_iso(following):
        raise AfterNextParking(
            "Tiden ligger efter nästa parkering ("
            f"{sv.datetime_short(parse_iso(following).astimezone(settings.tz))}).",
            following=parse_iso(following),
        )

    new_lat = lat if lat is not None else parking.lat
    new_lon = lon if lon is not None else parking.lon
    moved = (new_lat, new_lon) != (parking.lat, parking.lon)
    rules_changed = moved or chosen_gids is not None or section_gid is not None

    changes: dict[str, object] = {}
    if new_parked != parking.parked:
        changes["parked_at"] = [parking.parked_at, utc_iso(new_parked)]
    if moved:
        changes["position"] = [[parking.lat, parking.lon], [new_lat, new_lon]]

    evaluation: Evaluation | None = None
    if rules_changed:
        evaluation = evaluate(
            conn,
            car,
            lat=new_lat,
            lon=new_lon,
            parked_at=new_parked,
            settings=settings,
            chosen_gids=chosen_gids or (),
            section_gid=section_gid,
        )

    deadline_columns: dict[str, object] = {}
    if evaluation is not None:
        deadline_columns = {
            "section_gid": evaluation.section_gid,
            "in_permit_area": int(evaluation.in_permit),
            "deadline_at": utc_iso(evaluation.deadline.at) if evaluation.deadline.at else None,
            "deadline_state": str(evaluation.deadline.state),
            "deadline_reason": evaluation.deadline.reason,
            "deadline_confidence": evaluation.selection.confidence,
        }
    elif new_parked != parking.parked:
        # moving the time can change which ban comes next, even at the same spot
        evaluation = evaluate(
            conn,
            car,
            lat=new_lat,
            lon=new_lon,
            parked_at=new_parked,
            settings=settings,
            section_gid=parking.section_gid,
        )
        deadline_columns = {
            "deadline_at": utc_iso(evaluation.deadline.at) if evaluation.deadline.at else None,
            "deadline_state": str(evaluation.deadline.state),
            "deadline_reason": evaluation.deadline.reason,
        }

    if deadline_at is not None:
        deadline_columns["deadline_at"] = utc_iso(deadline_at)
        deadline_columns["deadline_state"] = str(
            DeadlineState.ILLEGAL_NOW if deadline_at <= new_parked else DeadlineState.OK
        )
        deadline_columns["deadline_reason"] = f"{MANUAL_PREFIX}: {text[:120]}"

    if deadline_columns:
        changes["deadline"] = [parking.deadline_at, deadline_columns.get("deadline_at")]
        if parking.deadline_reason != deadline_columns.get("deadline_reason"):
            changes["reason"] = [parking.deadline_reason, deadline_columns.get("deadline_reason")]

    with transaction(conn):
        fields = {
            "parked_at": utc_iso(new_parked),
            "lat": new_lat,
            "lon": new_lon,
            "deadline_computed_at": utc_iso(now),
        }
        fields.update(deadline_columns)
        assignments = ", ".join(f"{name} = ?" for name in fields)
        conn.execute(
            f"UPDATE parkings SET {assignments} WHERE id = ?",
            (*fields.values(), parking_id),
        )

        if evaluation is not None:
            conn.execute("DELETE FROM parking_rules WHERE parking_id = ?", (parking_id,))
            for hit in evaluation.selection.hits:
                conn.execute(
                    "INSERT OR IGNORE INTO parking_rules"
                    " (parking_id, kind, rule_gid, distance_m, detail, confirmed)"
                    " VALUES (?, 'miljo', ?, ?, ?, ?)",
                    (
                        parking_id,
                        hit.gid,
                        hit.distance_m,
                        hit.text,
                        int(evaluation.selection.confidence == CONFIDENCE_CONFIRMED),
                    ),
                )
            if evaluation.in_permit:
                conn.execute(
                    "INSERT OR IGNORE INTO parking_rules"
                    " (parking_id, kind, rule_gid, distance_m, detail, confirmed)"
                    " VALUES (?, 'permit', NULL, NULL, ?, 1)",
                    (parking_id, f"Boendeparkering {car.permit_area}, {car.permit_max_days} dygn"),
                )

        _event(
            conn,
            kind="parking_corrected",
            now=now,
            user_id=actor_id,
            car_id=car.id,
            parking_id=parking_id,
            detail=f"{text[:200]} | {json.dumps(changes, ensure_ascii=False, default=str)}",
        )

        if parking.is_open and evaluation is not None:
            notifications.sync_for_parking(
                conn,
                parking_id=parking_id,
                car_id=car.id,
                deadline=evaluation.deadline,
                logged_at=parking.logged,
                now=now,
                settings=settings,
                announce_skips=False,
                retime=True,
            )

    updated = get(conn, parking_id)
    assert updated is not None
    log.info("parking %s corrected by user %s: %s", parking_id, actor_id, ", ".join(changes) or "-")
    return updated


def history(
    conn: sqlite3.Connection, car_id: int, *, limit: int = 50, before: str | None = None
) -> list[sqlite3.Row]:
    """A page of parkings for one car, newest first, with the two people's names joined in."""
    sql = (
        "SELECT p.*, author.display_name AS author_name,"
        " ender.display_name AS ended_by_name"
        " FROM parkings p"
        " JOIN users author ON author.id = p.logged_by"
        " LEFT JOIN users ender ON ender.id = p.ended_by"
        " WHERE p.car_id = ?"
    )
    params: list[object] = [car_id]
    if before:
        sql += " AND p.parked_at < ?"
        params.append(before)
    sql += " ORDER BY p.parked_at DESC LIMIT ?"
    params.append(limit)
    return conn.execute(sql, params).fetchall()


def corrected_ids(conn: sqlite3.Connection, parking_ids: list[int]) -> set[int]:
    """Parkings that a human has changed by hand — the history's "ändrad för hand" badge."""
    if not parking_ids:
        return set()
    marks = ",".join("?" for _ in parking_ids)
    rows = conn.execute(
        f"SELECT DISTINCT parking_id FROM events"
        f" WHERE kind = 'parking_corrected' AND parking_id IN ({marks})",
        parking_ids,
    ).fetchall()
    return {row["parking_id"] for row in rows}


def last_event(conn: sqlite3.Connection, car_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT e.*, u.display_name AS user_name FROM events e"
        " LEFT JOIN users u ON u.id = e.user_id"
        " WHERE e.car_id = ? ORDER BY e.at DESC, e.id DESC LIMIT 1",
        (car_id,),
    ).fetchone()


# --- recompute after a data refresh (§9.5) -------------------------------------------


@dataclass(frozen=True)
class RecomputeReport:
    checked: int = 0
    changed: int = 0


def _snapshot_bans(conn: sqlite3.Connection, parking_id: int) -> tuple[Ban, ...]:
    """The bans of the snapshot's rules **as the dataset has them now**.

    The snapshot fixes *which* rules applied (D5); a refresh may change what those rules
    say. A gid that has disappeared from the dataset no longer bans anything — that is
    exactly the update the user wants to hear about.
    """
    rows = conn.execute(
        "SELECT DISTINCT m.day, m.start_hour, m.end_hour FROM parking_rules r"
        " JOIN miljo_rules m ON m.gid = r.rule_gid"
        " WHERE r.parking_id = ? AND r.kind = 'miljo'",
        (parking_id,),
    ).fetchall()
    return tuple(Ban(row["day"], row["start_hour"], row["end_hour"]) for row in rows)


def recompute_open(
    conn: sqlite3.Connection, *, settings: Settings, now: datetime
) -> RecomputeReport:
    """Re-derive every open parking's deadline and move its pending reminders with it."""
    checked = changed = 0
    for row in conn.execute("SELECT * FROM parkings WHERE ended_at IS NULL ORDER BY id").fetchall():
        parking = Parking.from_row(row)
        car = cars.get(conn, parking.car_id)
        if car is None:  # pragma: no cover - FK
            continue
        checked += 1
        permit_days = car.permit_max_days if parking.in_permit_area else 0
        deadline = compute(
            parking.parked.astimezone(settings.tz),
            _snapshot_bans(conn, parking.id),
            permit_days,
        )
        new_at = utc_iso(deadline.at) if deadline.at is not None else None
        if new_at == parking.deadline_at and str(deadline.state) == parking.deadline_state:
            continue

        with transaction(conn):
            conn.execute(
                "UPDATE parkings SET deadline_at = ?, deadline_state = ?, deadline_reason = ?,"
                " deadline_confidence = ?, deadline_computed_at = ? WHERE id = ?",
                (
                    new_at,
                    str(deadline.state),
                    deadline.reason,
                    parking.deadline_confidence,
                    utc_iso(now),
                    parking.id,
                ),
            )
            notifications.sync_for_parking(
                conn,
                parking_id=parking.id,
                car_id=car.id,
                deadline=deadline,
                logged_at=parking.logged,
                now=now,
                settings=settings,
                announce_skips=False,
                retime=True,
            )
            _event(
                conn,
                kind="deadline_recomputed",
                now=now,
                user_id=None,
                car_id=car.id,
                parking_id=parking.id,
                detail=f"{parking.deadline_at} -> {new_at}",
            )
        changed += 1
        log.info(
            "parking %s: deadline recomputed %s -> %s", parking.id, parking.deadline_at, new_at
        )
    return RecomputeReport(checked=checked, changed=changed)


# --- the status card (§9.4) ---------------------------------------------------------


@dataclass(frozen=True)
class Card:
    """Everything the status card needs, decided here so the template only prints."""

    kind: str  # ok | illegal | passed | unknown | empty
    tone: str  # ok | warn | danger | muted
    headline: str
    detail: str
    countdown: str | None = None
    chips: tuple[str, ...] = ()
    staleness: str | None = None
    data_age: str | None = None


def _detail(parking: Parking, rules: list[RuleRow]) -> str:
    """The reason chip: ``Miljöparkering 13:e 08–12 · 0 m`` / ``Boendeparkering 7 dygn``."""
    if parking.deadline_state == DeadlineState.NO_KNOWN_LIMIT:
        return "Inga datumregler hittades nära bilen"
    reason = parking.deadline_reason
    if reason.startswith("permit "):
        return f"Boendeparkering {reason.split(' ')[1]} dygn"
    if reason.startswith("miljöparkering"):
        chip = "Miljöparkering" + reason[len("miljöparkering") :]
        distances = [
            rule.distance_m
            for rule in rules
            if rule.kind == KIND_MILJO and rule.distance_m is not None
        ]
        return f"{chip} · {min(distances):.0f} m" if distances else chip
    if reason.startswith("ban active (day "):
        return reason_label(reason)
    if reason.startswith(MANUAL_PREFIX):
        # The chip already says "Ändrad för hand"; the detail line carries the why.
        comment = reason.split(":", 1)[1].strip() if ":" in reason else ""
        return f"”{comment}”" if comment else "Ändrad för hand"
    return reason


def _active_ban_end(parking: Parking, rules: list[RuleRow], tz) -> int | None:
    """The hour the running ban lifts, read back out of the snapshot's rule text.

    ``deadline_at`` is the parking instant when the state is ``ILLEGAL_NOW`` (invariant 3),
    so "gäller till 16:00" has to come from the rule itself — the same sentence the user
    would read on the sign, captured at logging time. The comparison must be in local time:
    the stored instant is UTC, and 12:30 UTC is 13:30 in Malmö.
    """
    local_parked = parking.parked.astimezone(tz)
    for rule in rules:
        if rule.kind != KIND_MILJO or not rule.detail:
            continue
        bans, _ = parse_bans_from_text(rule.detail, fallback=Ban(1, 0, 1))
        for ban in bans:
            if 1 <= ban.day <= 30 and ban_active(
                ban.day, ban.start_hour, ban.end_hour, local_parked
            ):
                return ban.end_hour
    return None


def describe(
    parking: Parking | None,
    *,
    car: Car,
    rules: list[RuleRow] | None = None,
    now: datetime,
    settings: Settings,
    dataset_age_hours: float | None = None,
) -> Card:
    """The card in one place, per §9.4's table."""
    tz = settings.tz

    if parking is None:
        return Card(
            kind="empty",
            tone="muted",
            headline="Ingen parkering loggad",
            detail="Tryck på ”Parkera här och nu” när du ställer bilen.",
        )

    rules = rules or []
    deadline_at = parking.deadline
    data_age = None
    if dataset_age_hours is not None and dataset_age_hours > 48:
        data_age = f"Reglerna uppdaterades för {sv.age_in_words(dataset_age_hours)} sedan"

    stale_hours = (now - parking.logged).total_seconds() / 3600
    staleness = (
        f"Positionen loggades för {sv.age_in_words(stale_hours)} sedan"
        if stale_hours > STALE_AFTER_HOURS
        else None
    )

    chips: list[str] = []
    if parking.is_retro:
        chips.append(f"Loggad i efterhand · {sv.datetime_short(parking.parked.astimezone(tz))}")
    if parking.is_pinned:
        chips.append("Plats satt för hand")
    if parking.deadline_reason.startswith(MANUAL_PREFIX):
        chips.append("Ändrad för hand")
    if parking.deadline_confidence == CONFIDENCE_CONSERVATIVE:
        count = len({rule.rule_gid for rule in rules if rule.rule_gid is not None})
        if count > 1:
            chips.append(
                f"Osäker: {count} regler inom {settings.geo_conservative_radius_m:.0f} m"
                " – kolla skylten"
            )

    if parking.deadline_state == DeadlineState.ILLEGAL_NOW:
        ban_end = _active_ban_end(parking, rules, tz)
        until = f" till {ban_end:02d}:00" if ban_end is not None else ""
        return Card(
            kind="illegal",
            tone="danger",
            headline=f"P-FÖRBUD GÄLLER NU{until}",
            detail=_detail(parking, rules),
            chips=tuple(chips),
            staleness=staleness,
            data_age=data_age,
        )

    if deadline_at is None:
        return Card(
            kind="unknown",
            tone="muted",
            headline="Ingen känd datumregel här",
            detail="Kontrollera skylten — vi känner inte till någon gräns på den här platsen.",
            chips=tuple(chips),
            staleness=staleness,
            data_age=data_age,
        )

    local_deadline = deadline_at.astimezone(tz)
    if deadline_at < now:
        return Card(
            kind="passed",
            tone="danger",
            headline="TIDEN ÄR UTE – flytta bilen",
            detail=f"Senast {sv.datetime_short(local_deadline)}",
            chips=tuple(chips),
            staleness=staleness,
            data_age=data_age,
        )

    return Card(
        kind="ok",
        tone="warn" if parking.deadline_confidence == CONFIDENCE_CONSERVATIVE else "ok",
        headline=f"Flytta senast {sv.datetime_short(local_deadline)}",
        detail=_detail(parking, rules),
        countdown=sv.countdown(deadline_at, now),
        chips=tuple(chips),
        staleness=staleness,
        data_age=data_age,
    )


__all__ = [
    "CONFIDENCE_CONFIRMED",
    "CONFIDENCE_CONSERVATIVE",
    "END_MOVED",
    "END_SUPERSEDED",
    "END_WRONG",
    "MANUAL_PREFIX",
    "STALE_AFTER_HOURS",
    "AfterNextParking",
    "BeforeOpenParking",
    "Card",
    "InTheFuture",
    "Parking",
    "ParkingError",
    "RuleRow",
    "Selection",
    "UnknownParking",
    "correct",
    "corrected_ids",
    "describe",
    "detect_permit",
    "end_parking",
    "get",
    "history",
    "last_event",
    "log_parking",
    "open_parking",
    "rules_of",
    "select_rule_set",
]
