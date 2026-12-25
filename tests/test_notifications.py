"""The two warnings: when they are scheduled, who gets them, and that they go once (§9.6).

The backbone is a fixed clock and a fake world — a throwaway SMTP server on a random port
and a monkeypatched pywebpush — so every case here is "given this time, these two people and
these channels, what happened?". The claim race is tested with real threads against real
SQLite connections, because that is the only way to trust an at-most-once guarantee.
"""

from __future__ import annotations

import socket
import sqlite3
import threading
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from pywebpush import WebPushException

from carhelper import cars, members, notifications, parkings, users, worker
from carhelper.app import create_app
from carhelper.config import Settings
from carhelper.db import connect, init_db
from carhelper.notify import messages
from carhelper.notify import webpush as webpush_module
from conftest import ADMIN_PASSWORD, ADMIN_USERNAME, build_settings, csrf_token, login

TZ = ZoneInfo("Europe/Stockholm")
NOW = datetime(2026, 12, 12, 16, 30, tzinfo=TZ)  # the §9.3 reference clock
POINT = (55.602857, 12.977609)


def local(moment_iso: str | None) -> str | None:
    if not moment_iso:
        return None
    return datetime.fromisoformat(moment_iso).astimezone(TZ).strftime("%Y-%m-%d %H:%M")


# --- a throwaway SMTP server --------------------------------------------------------


class FakeSMTP(threading.Thread):
    """Answers like an SMTP server and keeps what it was asked to deliver."""

    daemon = True

    def __init__(self) -> None:
        super().__init__()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = int(self.sock.getsockname()[1])
        self.sock.listen(8)
        self.messages: list[str] = []
        self._stop = threading.Event()

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(5)
                self._serve(conn)

    def _serve(self, conn: socket.socket) -> None:
        stream = conn.makefile("rwb", buffering=0)
        stream.write(b"220 fake ESMTP\r\n")
        data_mode = False
        buffer: list[str] = []
        while True:
            raw = stream.readline()
            if not raw:
                return
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if data_mode:
                if line == ".":
                    data_mode = False
                    self.messages.append("\n".join(buffer))
                    buffer = []
                    stream.write(b"250 OK\r\n")
                    continue
                buffer.append(line)
                continue
            verb = line.split(" ")[0].upper()
            if verb in {"EHLO", "HELO"}:
                stream.write(b"250-fake\r\n250 OK\r\n")
            elif verb == "DATA":
                data_mode = True
                stream.write(b"354 go ahead\r\n")
            elif verb == "QUIT":
                stream.write(b"221 bye\r\n")
                return
            else:
                stream.write(b"250 OK\r\n")

    def stop(self) -> None:
        self._stop.set()
        self.sock.close()


# --- the environment ----------------------------------------------------------------


@dataclass
class World:
    settings: Settings
    conn: sqlite3.Connection
    smtp: FakeSMTP
    pushes: list[dict[str, Any]]
    oskar: users.User
    anna: users.User
    car: cars.Car


@pytest.fixture
def world(tmp_path, monkeypatch: pytest.MonkeyPatch, mini_sources) -> Any:
    smtp = FakeSMTP()
    smtp.start()
    settings = build_settings(
        tmp_path,
        VAPID_PUBLIC_KEY="test-public-key",
        VAPID_PRIVATE_KEY="test-private-key",
        VAPID_SUBJECT="mailto:oskar@example.se",
        SMTP_HOST="127.0.0.1",
        SMTP_PORT=str(smtp.port),
        SMTP_FROM="bilen@example.se",
        SMTP_STARTTLS="false",
    )
    pushes: list[dict[str, Any]] = []
    monkeypatch.setattr(webpush_module, "webpush", lambda **kwargs: pushes.append(kwargs))

    from carhelper.ingest import ingest

    ingest(settings, sources=mini_sources, enforce_floor=False)
    init_db(settings)
    conn = connect(settings)
    oskar = users.create_user(
        conn, username=ADMIN_USERNAME, display_name="Oskar", password=ADMIN_PASSWORD, now=NOW
    )
    anna = users.create_user(
        conn,
        username="anna",
        display_name="Anna",
        password="anna-losenord-123",
        now=NOW,
        email="anna@example.se",
    )
    conn.execute("UPDATE users SET email = ? WHERE id = ?", ("oskar@example.se", oskar.id))
    car = cars.create(
        conn, name="Volvon", owner_id=oskar.id, now=NOW, permit_area="GK-Z", permit_max_days=7
    )
    world = World(
        settings=settings, conn=conn, smtp=smtp, pushes=pushes, oskar=oskar, anna=anna, car=car
    )
    try:
        yield world
    finally:
        conn.close()
        smtp.stop()


def park(world: World, *, at: datetime = NOW, chosen: tuple[int, ...] = (3930620,)):
    return parkings.log_parking(
        world.conn,
        car=world.car,
        user_id=world.oskar.id,
        lat=POINT[0],
        lon=POINT[1],
        position_source="gps",
        parked_at=at,
        logged_at=at,
        settings=world.settings,
        accuracy_m=8.0,
        chosen_gids=chosen,
    )


def rows(world: World) -> list[sqlite3.Row]:
    return world.conn.execute("SELECT * FROM notifications ORDER BY due_at, kind").fetchall()


def deliveries(world: World) -> list[sqlite3.Row]:
    return world.conn.execute("SELECT * FROM notification_deliveries ORDER BY id").fetchall()


def subscribe(world: World, user_id: int, endpoint: str = "https://push.example/abc") -> None:
    notifications.subscribe(
        world.conn,
        user_id=user_id,
        endpoint=endpoint,
        p256dh="p256dh-key",
        auth="auth-key",
        ua="iPhone",
        now=NOW,
    )


# --- scheduling (§9.6) --------------------------------------------------------------


def test_a_parking_gets_both_reminders_ahead_of_its_deadline(world: World) -> None:
    parking = park(world)
    assert local(parking.deadline_at) == "2026-12-19 16:30"  # the permit, as in §9.3

    scheduled = rows(world)
    assert [row["kind"] for row in scheduled] == ["chill", "critical"]
    # the evening before at 18:00, and four hours before, both local wall-clock times
    assert local(scheduled[0]["due_at"]) == "2026-12-18 18:00"
    assert local(scheduled[1]["due_at"]) == "2026-12-19 12:30"
    assert local(scheduled[0]["deadline_at"]) == "2026-12-19 16:30"


def test_a_ban_deadline_puts_the_critical_warning_four_hours_out(world: World) -> None:
    parking = park(world, at=datetime(2026, 12, 4, 18, 0, tzinfo=TZ))
    assert local(parking.deadline_at) == "2026-12-06 12:00"  # the 6th, 12–16

    scheduled = dict((row["kind"], local(row["due_at"])) for row in rows(world))
    assert scheduled["chill"] == "2026-12-05 18:00"
    assert scheduled["critical"] == "2026-12-06 08:00"  # 12:00 - 4h, already after 07:00


def test_a_retro_parking_does_not_get_a_reminder_it_already_missed(world: World) -> None:
    """Invariant 18: 20:00 on the 5th means the 18:00 chill is gone, not clamped."""
    park(world, at=datetime(2026, 12, 5, 20, 0, tzinfo=TZ))

    scheduled = rows(world)
    assert [row["kind"] for row in scheduled] == ["critical"]
    skipped = world.conn.execute("SELECT * FROM events WHERE kind = 'warnings_skipped'").fetchall()
    assert len(skipped) == 1
    assert skipped[0]["detail"] == "chill"


def test_the_same_reminder_is_never_scheduled_twice(world: World) -> None:
    """Invariant 8, structurally: ``UNIQUE(parking_id, kind)`` plus a sync that only moves."""
    parking = park(world)
    assert len(rows(world)) == 2

    deadline = _deadline_of(world, parking)
    notifications.sync_for_parking(
        world.conn,
        parking_id=parking.id,
        car_id=world.car.id,
        deadline=deadline,
        logged_at=parking.logged,
        now=NOW,
        settings=world.settings,
    )
    assert len(rows(world)) == 2


def _deadline_of(world: World, parking) -> Any:
    """Recompute the parking's deadline exactly as ``log_parking`` did."""
    from carhelper.deadlines import compute
    from carhelper.parkings import _snapshot_bans

    return compute(
        parking.parked.astimezone(TZ),
        _snapshot_bans(world.conn, parking.id),
        world.car.permit_max_days,
    )


# --- claiming and sending -----------------------------------------------------------


def test_two_workers_cannot_claim_the_same_reminder(world: World) -> None:
    park(world)
    row = rows(world)[0]
    results: list[bool] = []
    barrier = threading.Barrier(2)

    def attempt() -> None:
        other = connect(world.settings)
        try:
            barrier.wait(timeout=5)
            results.append(notifications.claim(other, row["id"], now=NOW))
        finally:
            other.close()

    threads = [threading.Thread(target=attempt) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert sorted(results) == [False, True]


def test_a_tick_sends_both_reminders_once(world: World) -> None:
    park(world)
    subscribe(world, world.oskar.id)

    # after the chill (18:00 the day before) but before the deadline: both are due
    report = worker.tick(
        world.conn, now=datetime(2026, 12, 19, 13, 0, tzinfo=TZ), settings=world.settings
    )
    # two reminders, and two deliveries each (push + email)
    assert (report.claimed, report.sent, report.failed) == (2, 4, 0)
    assert len(world.pushes) == 2
    payload = world.pushes[0]["data"]
    assert "Volvon står kvar" in payload or "Dags att flytta Volvon" in payload

    # the second pass finds nothing: the claim already happened
    again = worker.tick(
        world.conn, now=datetime(2026, 12, 19, 13, 1, tzinfo=TZ), settings=world.settings
    )
    assert (again.claimed, again.sent) == (0, 0)
    assert len(world.pushes) == 2


def test_the_worker_sends_email_as_well_as_push(world: World) -> None:
    park(world)
    subscribe(world, world.oskar.id)
    worker.tick(world.conn, now=datetime(2026, 12, 19, 13, 0, tzinfo=TZ), settings=world.settings)

    assert len(world.smtp.messages) == 2
    assert "To: oskar@example.se" in world.smtp.messages[0]
    assert "Subject: " in world.smtp.messages[0]
    statuses = {(row["channel"], row["status"]) for row in deliveries(world)}
    assert statuses == {("webpush", "sent"), ("email", "sent")}


def test_a_broken_email_does_not_stop_the_push(world: World) -> None:
    park(world)
    subscribe(world, world.oskar.id)
    world.smtp.stop()  # the port is closed now

    report = worker.tick(
        world.conn, now=datetime(2026, 12, 19, 13, 0, tzinfo=TZ), settings=world.settings
    )
    assert report.claimed == 2
    assert report.sent == 2  # the two pushes
    assert report.failed == 2  # the two emails
    assert len(world.pushes) == 2
    failed = [row for row in deliveries(world) if row["status"] == "failed"]
    assert {row["channel"] for row in failed} == {"email"}
    assert all("E-post misslyckades" in row["error"] for row in failed)


def test_a_dead_subscription_is_pruned(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    park(world)
    subscribe(world, world.oskar.id)

    def gone(**kwargs: Any) -> None:
        raise WebPushException("gone", response=_Response(410))

    monkeypatch.setattr(webpush_module, "webpush", gone)
    report = worker.tick(
        world.conn, now=datetime(2026, 12, 19, 13, 0, tzinfo=TZ), settings=world.settings
    )

    # the first push is refused with 410, the subscription is pruned, and the second
    # reminder simply has no push left to try — the email still goes out
    assert (report.failed, report.sent) == (1, 2)
    assert world.conn.execute("SELECT COUNT(*) AS n FROM push_subscriptions").fetchone()["n"] == 0


class _Response:
    def __init__(self, status: int) -> None:
        self.status_code = status

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<_Response {self.status_code}>"


def test_ending_a_parking_cancels_what_was_not_sent(world: World) -> None:
    parking = park(world)
    subscribe(world, world.oskar.id)
    parkings.end_parking(
        world.conn, parking.id, user_id=world.oskar.id, reason="moved", now=NOW + timedelta(hours=1)
    )

    report = worker.tick(
        world.conn, now=datetime(2026, 12, 19, 13, 0, tzinfo=TZ), settings=world.settings
    )
    assert (report.claimed, report.sent) == (0, 0)
    assert all(row["cancelled_at"] for row in rows(world))
    assert world.pushes == []


def test_superseding_a_parking_also_cancels_its_reminders(world: World) -> None:
    first = park(world, at=datetime(2026, 12, 4, 18, 0, tzinfo=TZ))
    park(world, at=datetime(2026, 12, 7, 9, 0, tzinfo=TZ))

    stale = world.conn.execute(
        "SELECT * FROM notifications WHERE parking_id = ?", (first.id,)
    ).fetchall()
    assert len(stale) == 2
    assert all(row["cancelled_at"] for row in stale)


def test_a_reminder_whose_deadline_is_long_gone_is_expired(world: World) -> None:
    park(world)
    report = worker.tick(
        world.conn, now=datetime(2026, 12, 19, 23, 30, tzinfo=TZ), settings=world.settings
    )
    assert (report.claimed, report.sent) == (0, 0)
    assert report.expired == 2
    assert all(row["expired_at"] for row in rows(world))


# --- who, and on what ---------------------------------------------------------------


def test_a_channel_switched_off_is_skipped(world: World) -> None:
    park(world)
    subscribe(world, world.oskar.id)
    world.conn.execute("UPDATE users SET notify_push = 0 WHERE id = ?", (world.oskar.id,))

    report = worker.tick(
        world.conn, now=datetime(2026, 12, 19, 13, 0, tzinfo=TZ), settings=world.settings
    )
    assert report.sent == 2  # the two emails
    assert world.pushes == []
    assert {row["channel"] for row in deliveries(world)} == {"email"}


def test_every_member_of_the_car_gets_their_own_copy(world: World) -> None:
    """Invariant 24: the fan-out is per member, at dispatch time."""
    park(world)
    members.add(
        world.conn, world.car.id, world.anna.id, added_by=world.oskar.id, role="member", now=NOW
    )
    subscribe(world, world.oskar.id, endpoint="https://push.example/oskar")

    worker.tick(world.conn, now=datetime(2026, 12, 19, 13, 0, tzinfo=TZ), settings=world.settings)

    by_user = {}
    for row in deliveries(world):
        by_user.setdefault(row["user_id"], set()).add(row["channel"])
    assert by_user[world.oskar.id] == {"webpush", "email"}
    assert by_user[world.anna.id] == {"email"}


def test_a_member_added_after_the_send_gets_nothing_retroactively(world: World) -> None:
    parking = park(world)
    subscribe(world, world.oskar.id)
    worker.tick(world.conn, now=datetime(2026, 12, 19, 13, 0, tzinfo=TZ), settings=world.settings)

    members.add(
        world.conn, parking.car_id, world.anna.id, added_by=world.oskar.id, role="member", now=NOW
    )
    again = worker.tick(
        world.conn, now=datetime(2026, 12, 19, 13, 5, tzinfo=TZ), settings=world.settings
    )
    assert again.claimed == 0
    assert all(row["user_id"] != world.anna.id for row in deliveries(world))


def test_without_vapid_keys_push_is_skipped_not_failed(world: World) -> None:
    park(world)
    subscribe(world, world.oskar.id)
    world.conn.execute("UPDATE users SET notify_email = 0 WHERE id = ?", (world.oskar.id,))
    without_keys = replace(world.settings, vapid_private_key=None, vapid_public_key=None)

    report = worker.tick(
        world.conn, now=datetime(2026, 12, 19, 13, 0, tzinfo=TZ), settings=without_keys
    )
    assert report.skipped == 2
    assert {row["status"] for row in deliveries(world)} == {"skipped"}


# --- the copy (§7.5) ----------------------------------------------------------------


def test_the_copy_is_the_one_in_the_plan(world: World) -> None:
    parking = park(world)
    chill = messages.build(
        "chill",
        car_name="Volvon",
        parking_id=parking.id,
        lat=POINT[0],
        lon=POINT[1],
        address_label=None,
        reason=parking.deadline_reason,
        deadline_local=datetime(2026, 12, 19, 16, 30, tzinfo=TZ),
    )
    assert chill.title == "Volvon står kvar"
    assert chill.body == (
        "Bilen står kvar på 55.60286, 12.97761."
        " Flytta senast i morgon 16:30 (Boendeparkering 7 dagar)."
    )
    assert chill.tag == f"parking-{parking.id}-chill"

    critical = messages.build(
        "critical",
        car_name="Volvon",
        parking_id=parking.id,
        lat=POINT[0],
        lon=POINT[1],
        address_label=None,
        reason="miljöparkering 6:e 12–16",
        deadline_local=datetime(2026, 12, 6, 12, 0, tzinfo=TZ),
    )
    assert critical.title == "Dags att flytta Volvon"
    assert critical.body == "Snart dags: flytta bilen inom 4 timmar (senast 12:00)."
    assert messages.reason_label("miljöparkering 6:e 12–16") == "Miljöparkering 6:e 12–16"


def test_the_push_payload_is_what_the_service_worker_reads(world: World) -> None:
    park(world)
    subscribe(world, world.oskar.id)
    worker.tick(world.conn, now=datetime(2026, 12, 19, 13, 0, tzinfo=TZ), settings=world.settings)

    import json

    payload = json.loads(world.pushes[0]["data"])
    assert set(payload) == {"title", "body", "url", "tag"}
    assert payload["url"] == "/app"


# --- the HTTP surface ---------------------------------------------------------------


@pytest.fixture
def browser(world: World) -> Any:
    with TestClient(create_app(world.settings)) as client:
        assert login(client).status_code == 303
        yield client


def test_the_settings_page_renders_the_channels(browser: TestClient) -> None:
    page = browser.get("/installningar")
    assert page.status_code == 200
    assert "Notiser i telefonen" in page.text
    assert "Inga enheter är påslagna ännu." in page.text


def test_saving_the_settings_stores_the_address_and_the_toggles(
    world: World, browser: TestClient
) -> None:
    response = browser.post(
        "/installningar",
        data={"csrf_token": csrf_token(browser), "email": "ny@example.se", "notify_email": "1"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/installningar?sparad=1"

    row = world.conn.execute("SELECT * FROM users WHERE username = ?", (ADMIN_USERNAME,)).fetchone()
    assert row["email"] == "ny@example.se"
    assert row["notify_email"] == 1
    assert row["notify_push"] == 0  # an unchecked box is off, not "unchanged"


def test_an_address_that_is_not_an_address_is_refused(world: World, browser: TestClient) -> None:
    response = browser.post(
        "/installningar",
        data={"csrf_token": csrf_token(browser), "email": "inte-en-adress"},
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "E-postadressen ser inte ut som en adress." in response.text


def test_subscribing_and_unsubscribing_over_the_api(world: World, browser: TestClient) -> None:
    token = csrf_token(browser)
    body = {
        "endpoint": "https://push.example/device-1",
        "keys": {"p256dh": "abc", "auth": "def"},
    }
    created = browser.post("/api/push/subscribe", json=body, headers={"X-CSRF-Token": token})
    assert created.status_code == 201
    assert world.conn.execute("SELECT COUNT(*) AS n FROM push_subscriptions").fetchone()["n"] == 1

    # re-subscribing the same endpoint is an update, not a duplicate
    again = browser.post("/api/push/subscribe", json=body, headers={"X-CSRF-Token": token})
    assert again.status_code == 201
    assert world.conn.execute("SELECT COUNT(*) AS n FROM push_subscriptions").fetchone()["n"] == 1

    removed = browser.request(
        "DELETE",
        "/api/push/subscribe",
        json={"endpoint": "https://push.example/device-1"},
        headers={"X-CSRF-Token": token},
    )
    assert removed.status_code == 204
    twice = browser.request(
        "DELETE",
        "/api/push/subscribe",
        json={"endpoint": "https://push.example/device-1"},
        headers={"X-CSRF-Token": token},
    )
    assert twice.status_code == 404
    assert twice.json()["error"]["code"] == "unknown_subscription"


def test_a_subscription_without_keys_is_refused(world: World, browser: TestClient) -> None:
    response = browser.post(
        "/api/push/subscribe",
        json={"endpoint": "https://push.example/x"},
        headers={"X-CSRF-Token": csrf_token(browser)},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_keys"


def test_the_test_button_reports_what_happened(world: World, browser: TestClient) -> None:
    token = csrf_token(browser)
    subscribe(world, world.oskar.id)

    pushed = browser.post(
        "/api/notifications/test",
        json={"channel": "webpush"},
        headers={"X-CSRF-Token": token},
    )
    assert pushed.status_code == 202
    assert world.pushes[0]["subscription_info"]["endpoint"] == "https://push.example/abc"

    mailed = browser.post(
        "/api/notifications/test",
        json={"channel": "email"},
        headers={"X-CSRF-Token": token},
    )
    assert mailed.status_code == 202
    assert "Testnotis" in world.smtp.messages[0]

    bad = browser.post(
        "/api/notifications/test",
        json={"channel": "sms"},
        headers={"X-CSRF-Token": token},
    )
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "invalid_channel"


def test_a_channel_that_is_not_configured_answers_409(world: World) -> None:
    subscribe(world, world.oskar.id)
    without_keys = replace(world.settings, vapid_private_key=None, vapid_public_key=None)
    with TestClient(create_app(without_keys)) as client:
        assert login(client).status_code == 303
        response = client.post(
            "/api/notifications/test",
            json={"channel": "webpush"},
            headers={"X-CSRF-Token": csrf_token(client)},
        )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "channel_unavailable"


def test_the_service_worker_is_served_from_the_root(browser: TestClient) -> None:
    response = browser.get("/sw.js")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/javascript")
    assert 'addEventListener("push"' in response.text


# --- recompute (§9.5) ---------------------------------------------------------------


def test_a_refresh_that_moves_the_deadline_moves_the_reminders(world: World) -> None:
    parking = park(world, at=datetime(2026, 12, 4, 18, 0, tzinfo=TZ))
    assert local(parking.deadline_at) == "2026-12-06 12:00"

    # the dataset now says the 6th's window is gone; only the 15th bans anything
    world.conn.execute("UPDATE miljo_rules SET day = 15 WHERE day = 6")

    report = parkings.recompute_open(
        world.conn, settings=world.settings, now=datetime(2026, 12, 5, 9, 0, tzinfo=TZ)
    )
    assert report.changed == 1

    moved = parkings.get(world.conn, parking.id)
    assert moved is not None
    # with the 6th gone, the permit (7 days from the 4th) is the next thing to happen
    assert local(moved.deadline_at) == "2026-12-11 18:00"
    # the deadline moved *later*, and the reminders moved with it (a warning about a
    # deadline that is still a week out would be a lie)
    assert local(rows(world)[0]["due_at"]) == "2026-12-10 18:00"
    event = world.conn.execute("SELECT * FROM events WHERE kind = 'deadline_recomputed'").fetchone()
    assert event is not None


def test_a_refresh_that_changes_nothing_writes_nothing(world: World) -> None:
    park(world)
    report = parkings.recompute_open(
        world.conn, settings=world.settings, now=datetime(2026, 12, 13, 9, 0, tzinfo=TZ)
    )
    assert (report.checked, report.changed) == (1, 0)


# --- the worker's CLI ---------------------------------------------------------------


def test_the_once_command_sends_one_push_and_the_second_run_sends_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The phase-6 acceptance, as a test: ``--once --now …`` then the same again."""
    park(world)
    subscribe(world, world.oskar.id)
    monkeypatch.setenv("SECRET_KEY", world.settings.secret_key)
    monkeypatch.setenv("DATA_DIR", str(world.settings.data_dir))
    monkeypatch.setenv("VAPID_PUBLIC_KEY", "test-public-key")
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "test-private-key")
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:oskar@example.se")

    first = worker.main(["--once", "--now", "2026-12-18T18:01:00+01:00"])
    assert first == 0
    assert "sent=1" in capsys.readouterr().out
    assert len(world.pushes) == 1

    second = worker.main(["--once", "--now", "2026-12-18T18:02:00+01:00"])
    assert second == 0
    assert "sent=0" in capsys.readouterr().out
    assert len(world.pushes) == 1


# --- the loop and the refresh -------------------------------------------------------


def test_the_lifespan_starts_and_stops_the_worker(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The loop is a task the app owns: started at boot, cancelled on shutdown."""
    started = threading.Event()
    stopped = threading.Event()

    async def fake_loop(settings: Settings) -> None:
        started.set()
        try:
            await __import__("asyncio").sleep(3600)
        finally:
            stopped.set()

    monkeypatch.setattr(worker, "run_forever", fake_loop)
    live = replace(world.settings, worker_enabled=True)
    with TestClient(create_app(live)):
        assert started.wait(timeout=5)
    assert stopped.wait(timeout=5)


def test_the_worker_does_not_run_when_it_is_switched_off(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = threading.Event()

    async def fake_loop(settings: Settings) -> None:  # pragma: no cover - must not run
        called.set()

    monkeypatch.setattr(worker, "run_forever", fake_loop)
    with TestClient(create_app(replace(world.settings, worker_enabled=False))):
        pass
    assert not called.is_set()


def test_fresh_geodata_is_not_refetched(world: World) -> None:
    park(world)
    assert worker.refresh_geodata(world.conn, settings=world.settings, now=NOW) is None


def test_old_content_with_a_fresh_poll_is_not_refetched(world: World) -> None:
    """`fetched_at` ages while the content is unchanged; only `checked_at` drives the refresh."""
    park(world)
    world.conn.execute(
        "UPDATE dataset_meta SET fetched_at = ?, checked_at = ?",
        (
            (NOW - timedelta(days=3)).astimezone(UTC).isoformat(),
            (NOW - timedelta(hours=1)).astimezone(UTC).isoformat(),
        ),
    )
    assert worker.refresh_geodata(world.conn, settings=world.settings, now=NOW) is None


def test_stale_geodata_is_refetched_and_the_parking_recomputed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    park(world, at=datetime(2026, 12, 4, 18, 0, tzinfo=TZ))
    # pretend the source was last polled three days ago
    stale = (NOW - timedelta(days=3)).astimezone(UTC).isoformat()
    world.conn.execute("UPDATE dataset_meta SET fetched_at = ?, checked_at = ?", (stale, stale))

    from carhelper import ingest as ingest_module

    calls: list[Settings] = []

    class _Report:
        unchanged = False

    def fake_ingest(settings: Settings, **kwargs: Any) -> Any:
        calls.append(settings)
        world.conn.execute("UPDATE miljo_rules SET day = 15 WHERE day = 6")
        return _Report()

    monkeypatch.setattr(ingest_module, "ingest", fake_ingest)
    changed = worker.refresh_geodata(world.conn, settings=world.settings, now=NOW)

    assert calls and changed == 1
    moved = parkings.get(world.conn, 1)
    assert moved is not None
    assert local(moved.deadline_at) == "2026-12-11 18:00"


def test_a_missed_reminder_is_visible_in_the_history(world: World, browser: TestClient) -> None:
    """§9.6: an expired reminder is "Missad påminnelse" in history, not silence."""
    park(world)
    worker.tick(world.conn, now=datetime(2026, 12, 19, 23, 30, tzinfo=TZ), settings=world.settings)

    page = browser.get("/historik")
    assert page.status_code == 200
    assert "missad påminnelse" in page.text


def test_a_normal_parking_has_no_missed_chip(world: World, browser: TestClient) -> None:
    park(world)
    page = browser.get("/historik")
    assert "missad påminnelse" not in page.text
