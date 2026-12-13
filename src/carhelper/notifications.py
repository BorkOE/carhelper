"""Scheduling, claiming and fan-out of the two warnings (§9.6).

The invariants this module exists for:

* **8** — at most one notification per ``(parking_id, kind)``: the ``UNIQUE`` index makes it
  structural, and :func:`sync_for_parking` only ever inserts or moves a row, never duplicates;
* **18** — a warning whose instant is not after ``logged_at`` is *not created*; the parking
  gets a single ``warnings_skipped`` event instead, which is what explains the silence in
  history after a retroactive logging;
* **24** — the fan-out happens at dispatch time to the members of *that parking's car*,
  through each member's own channels, so somebody added later does not receive a warning
  that was already sent.

The claim is the whole delivery guarantee: ``UPDATE … WHERE sent_at IS NULL`` and a
``rowcount`` of exactly 1. Two workers, or one worker restarted mid-tick, cannot both win.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import cars, users
from .config import Settings
from .db import parse_iso, utc_iso
from .deadlines import Deadline, warn_times
from .notify import (
    CHANNEL_EMAIL,
    CHANNEL_WEBPUSH,
    ChannelError,
    ChannelUnavailable,
    Delivery,
    Message,
    messages,
)
from .notify import email as email_channel
from .notify import webpush as webpush_channel

log = logging.getLogger("carhelper.notifications")

CHILL = messages.CHILL
CRITICAL = messages.CRITICAL
KINDS = (CHILL, CRITICAL)

# §9.6: a reminder more than this late is worthless — expire it instead of sending it.
OVERDUE_GRACE = timedelta(hours=6)

# Nominal instants are computed by asking warn_times with "never suppress"; the real filter
# is the comparison with logged_at below.
_NO_SUPPRESSION = timedelta(days=400)

_SENDERS = {CHANNEL_WEBPUSH: webpush_channel.send, CHANNEL_EMAIL: email_channel.send}


@dataclass(frozen=True)
class ScheduleReport:
    kept: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()


@dataclass(frozen=True)
class DispatchReport:
    sent: int = 0
    failed: int = 0
    skipped: int = 0

    def __add__(self, other: DispatchReport) -> DispatchReport:
        return DispatchReport(
            sent=self.sent + other.sent,
            failed=self.failed + other.failed,
            skipped=self.skipped + other.skipped,
        )


def nominal_instants(deadline: Deadline, *, settings: Settings) -> dict[str, datetime | None]:
    """When the two warnings *would* be sent, before the ``logged_at`` filter."""
    if deadline.at is None:
        return {CHILL: None, CRITICAL: None}
    times = warn_times(
        deadline,
        not_before=deadline.at - _NO_SUPPRESSION,
        chill_local_time=settings.warn_chill_local_time,
        chill_days_before=settings.warn_chill_days_before,
        critical_hours_before=settings.warn_critical_hours_before,
        critical_earliest_local=settings.warn_critical_earliest_local,
    )
    return {CHILL: times.chill_at, CRITICAL: times.critical_at}


def sync_for_parking(
    conn: sqlite3.Connection,
    *,
    parking_id: int,
    car_id: int,
    deadline: Deadline,
    logged_at: datetime,
    now: datetime,
    settings: Settings,
    announce_skips: bool = True,
    retime: bool = False,
) -> ScheduleReport:
    """Create (or move earlier) the parking's reminder rows.

    Called when a parking is logged and again when a data refresh moves its deadline. On the
    second call a pending row may only move *earlier* (§9.5) unless ``retime`` is set, which
    the refresh uses to keep a reminder honest about a deadline that moved in either
    direction — "flytta senast i morgon" about next week is worse than silence.
    """
    deadline_iso = utc_iso(deadline.at) if deadline.at is not None else None
    kept: list[str] = []
    skipped: list[str] = []

    for kind, moment in nominal_instants(deadline, settings=settings).items():
        if moment is None:
            continue
        if moment <= logged_at:
            skipped.append(kind)
            continue
        kept.append(kind)

        existing = conn.execute(
            "SELECT id, due_at, sent_at, cancelled_at, expired_at FROM notifications"
            " WHERE parking_id = ? AND kind = ?",
            (parking_id, kind),
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO notifications (parking_id, kind, due_at, deadline_at)"
                " VALUES (?, ?, ?, ?)",
                (parking_id, kind, utc_iso(moment), deadline_iso),
            )
            continue
        if existing["sent_at"] or existing["cancelled_at"] or existing["expired_at"]:
            continue
        current = parse_iso(existing["due_at"])
        if moment < current or (retime and moment != current):
            conn.execute(
                "UPDATE notifications SET due_at = ?, deadline_at = ? WHERE id = ?",
                (utc_iso(moment), deadline_iso, existing["id"]),
            )

    if announce_skips and skipped:
        conn.execute(
            "INSERT INTO events (at, user_id, car_id, parking_id, kind, detail)"
            " VALUES (?, NULL, ?, ?, 'warnings_skipped', ?)",
            (utc_iso(now), car_id, parking_id, ", ".join(skipped)),
        )
    if kept or skipped:
        log.info("parking %s: reminders %s, skipped %s", parking_id, kept or "-", skipped or "-")
    return ScheduleReport(kept=tuple(kept), skipped=tuple(skipped))


def cancel_for_parking(conn: sqlite3.Connection, parking_id: int, *, now: datetime) -> int:
    """§9.6: ending a parking cancels whatever has not been sent."""
    cursor = conn.execute(
        "UPDATE notifications SET cancelled_at = ?"
        " WHERE parking_id = ? AND sent_at IS NULL AND cancelled_at IS NULL AND expired_at IS NULL",
        (utc_iso(now), parking_id),
    )
    return cursor.rowcount or 0


def expire_overdue(conn: sqlite3.Connection, *, now: datetime) -> int:
    """A reminder whose deadline is long gone is expired, not sent late."""
    cutoff = utc_iso(now - OVERDUE_GRACE)
    cursor = conn.execute(
        "UPDATE notifications SET expired_at = ?"
        " WHERE sent_at IS NULL AND cancelled_at IS NULL AND expired_at IS NULL"
        " AND deadline_at IS NOT NULL AND deadline_at < ?",
        (utc_iso(now), cutoff),
    )
    return cursor.rowcount or 0


def missed(conn: sqlite3.Connection, parking_ids: list[int]) -> set[int]:
    """Parkings whose reminder expired without being sent — the "missad påminnelse" chip.

    Expiry happens when the app was down past ``deadline + OVERDUE_GRACE``; the user deserves
    to see that the warning never arrived, not just its absence.
    """
    if not parking_ids:
        return set()
    marks = ",".join("?" for _ in parking_ids)
    rows = conn.execute(
        f"SELECT DISTINCT parking_id FROM notifications"
        f" WHERE expired_at IS NOT NULL AND parking_id IN ({marks})",
        parking_ids,
    ).fetchall()
    return {row["parking_id"] for row in rows}


def due(conn: sqlite3.Connection, *, now: datetime) -> list[sqlite3.Row]:
    """Reminders that are ready to send, joined to their parking."""
    return conn.execute(
        "SELECT n.id AS notification_id, n.kind AS kind, n.due_at AS due_at, p.*"
        " FROM notifications n JOIN parkings p ON p.id = n.parking_id"
        " WHERE n.sent_at IS NULL AND n.cancelled_at IS NULL AND n.expired_at IS NULL"
        " AND n.due_at <= ?"
        " ORDER BY n.due_at, n.id",
        (utc_iso(now),),
    ).fetchall()


def claim(conn: sqlite3.Connection, notification_id: int, *, now: datetime) -> bool:
    """The at-most-once guarantee: exactly one caller sees ``rowcount == 1``."""
    cursor = conn.execute(
        "UPDATE notifications SET sent_at = ? WHERE id = ? AND sent_at IS NULL",
        (utc_iso(now), notification_id),
    )
    return (cursor.rowcount or 0) == 1


def dispatch(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    now: datetime,
    settings: Settings,
) -> DispatchReport:
    """Fan a claimed reminder out to the car's members, through each one's own channels."""
    car = cars.get(conn, row["car_id"])
    if car is None:  # pragma: no cover - the FK makes this impossible
        return DispatchReport()

    deadline_at = row["deadline_at"]
    message = messages.build(
        row["kind"],
        car_name=car.name,
        parking_id=row["id"],
        lat=row["lat"],
        lon=row["lon"],
        address_label=row["address_label"],
        reason=row["deadline_reason"],
        deadline_local=parse_iso(deadline_at).astimezone(settings.tz)
        if deadline_at
        else now.astimezone(settings.tz),
    )

    report = DispatchReport()
    for member in cars.members(conn, car.id):  # invariant 24: members at dispatch time
        if member.is_disabled:
            continue
        user = users.get(conn, member.user_id)
        if user is None:
            continue
        for delivery in _deliveries_for(conn, user, settings=settings):
            report += _send_one(
                conn, row["notification_id"], delivery, message, now=now, settings=settings
            )
    return report


def _deliveries_for(
    conn: sqlite3.Connection, user: users.User, *, settings: Settings
) -> list[Delivery]:
    """One delivery per channel this member has actually set up and not switched off."""
    deliveries: list[Delivery] = []
    if user.notify_push:
        for sub in conn.execute(
            "SELECT endpoint, p256dh, auth FROM push_subscriptions WHERE user_id = ?",
            (user.id,),
        ):
            deliveries.append(
                Delivery(
                    channel=CHANNEL_WEBPUSH,
                    user_id=user.id,
                    address=sub["endpoint"],
                    keys={"p256dh": sub["p256dh"], "auth": sub["auth"]},
                )
            )
    if user.notify_email and user.email:
        deliveries.append(Delivery(channel=CHANNEL_EMAIL, user_id=user.id, address=user.email))
    return deliveries


def _send_one(
    conn: sqlite3.Connection,
    notification_id: int,
    delivery: Delivery,
    message: Message,
    *,
    now: datetime,
    settings: Settings,
) -> DispatchReport:
    existing = conn.execute(
        "SELECT id FROM notification_deliveries"
        " WHERE notification_id = ? AND user_id = ? AND channel = ? AND endpoint IS ?",
        (notification_id, delivery.user_id, delivery.channel, delivery.address),
    ).fetchone()
    if existing is None:
        conn.execute(
            "INSERT INTO notification_deliveries"
            " (notification_id, user_id, channel, endpoint, status) VALUES (?, ?, ?, ?, 'pending')",
            (notification_id, delivery.user_id, delivery.channel, delivery.address),
        )
        delivery_id = conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
    else:
        delivery_id = existing["id"]

    try:
        _SENDERS[delivery.channel](conn, delivery, message, settings=settings)
    except ChannelUnavailable as exc:
        _finish(conn, delivery_id, "skipped", str(exc), now=now)
        return DispatchReport(skipped=1)
    except ChannelError as exc:
        _finish(conn, delivery_id, "failed", str(exc), now=now)
        return DispatchReport(failed=1)
    _finish(conn, delivery_id, "sent", None, now=now)
    return DispatchReport(sent=1)


def _finish(
    conn: sqlite3.Connection,
    delivery_id: int,
    status: str,
    error: str | None,
    *,
    now: datetime,
) -> None:
    conn.execute(
        "UPDATE notification_deliveries SET status = ?, attempted_at = ?, error = ? WHERE id = ?",
        (status, utc_iso(now), error, delivery_id),
    )
    if status == "failed":
        log.warning("delivery %s failed: %s", delivery_id, error)


# --- push subscriptions -------------------------------------------------------------


def subscribe(
    conn: sqlite3.Connection,
    *,
    user_id: int,
    endpoint: str,
    p256dh: str,
    auth: str,
    ua: str | None,
    now: datetime,
) -> None:
    """Store (or refresh) one browser's push subscription.

    The endpoint is the identity: the same phone re-subscribing updates its keys and its
    owner, which is also how a shared device stops belonging to the previous account.
    """
    conn.execute(
        "INSERT INTO push_subscriptions (user_id, endpoint, p256dh, auth, ua, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(endpoint) DO UPDATE SET"
        " user_id = excluded.user_id, p256dh = excluded.p256dh, auth = excluded.auth,"
        " ua = excluded.ua",
        (user_id, endpoint, p256dh, auth, (ua or "")[:300] or None, utc_iso(now)),
    )


def unsubscribe(conn: sqlite3.Connection, *, user_id: int, endpoint: str) -> bool:
    cursor = conn.execute(
        "DELETE FROM push_subscriptions WHERE user_id = ? AND endpoint = ?", (user_id, endpoint)
    )
    return (cursor.rowcount or 0) > 0


def subscriptions_of(conn: sqlite3.Connection, user_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM push_subscriptions WHERE user_id = ? ORDER BY created_at DESC",
        (user_id,),
    ).fetchall()


def send_test(
    conn: sqlite3.Connection,
    user: users.User,
    channel: str,
    *,
    settings: Settings,
    now: datetime,
) -> str:
    """The settings page's "skicka testnotis": report what happened, do not pretend."""
    message = Message(
        title="Testnotis",
        body="Det här är en testnotis från Vart fan är bilen?! Om du ser den fungerar kanalen.",
        url="/app",
        tag="test",
    )
    deliveries = [d for d in _deliveries_for(conn, user, settings=settings) if d.channel == channel]
    if not deliveries:
        raise ChannelUnavailable("Kanalen är inte påslagen eller har ingen mottagare.")
    for delivery in deliveries:
        _SENDERS[channel](conn, delivery, message, settings=settings)
    log.info("test notification sent to %s via %s", user.username, channel)
    return "sent"


__all__ = [
    "CHILL",
    "CRITICAL",
    "KINDS",
    "OVERDUE_GRACE",
    "DispatchReport",
    "ScheduleReport",
    "cancel_for_parking",
    "claim",
    "dispatch",
    "due",
    "expire_overdue",
    "nominal_instants",
    "send_test",
    "sync_for_parking",
]
