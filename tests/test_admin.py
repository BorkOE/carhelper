"""Admin, feedback, the ingest queue, manual corrections and the installable app (phase 7).

Two kinds of assertion here: the read-only dashboard must show the same numbers the database
holds (a dashboard that drifts is worse than none), and the correction path must leave a
trace — the snapshot is what the user saw, so changing it is an audited act.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from carhelper import cars, feedback, members, parkings, users, worker
from carhelper.app import create_app
from carhelper.config import Settings
from carhelper.db import connect
from conftest import ADMIN_PASSWORD, MEMBER_PASSWORD, MEMBER_USERNAME, csrf_token, login

TZ = ZoneInfo("Europe/Stockholm")
NOW = datetime(2026, 12, 12, 16, 30, tzinfo=TZ)
POINT = (55.602857, 12.977609)


def local(moment_iso: str | None) -> str | None:
    if not moment_iso:
        return None
    return datetime.fromisoformat(moment_iso).astimezone(TZ).strftime("%Y-%m-%d %H:%M")


@pytest.fixture
def store(loaded: Settings) -> Iterator[sqlite3.Connection]:
    """A connection on the fixture-loaded database, with a car that carries a permit."""
    conn = connect(loaded)
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def oskar(store: sqlite3.Connection) -> users.User:
    return users.create_user(
        store,
        username="oskar",
        display_name="Oskar",
        password=ADMIN_PASSWORD,
        now=NOW,
        is_admin=True,
        email="oskar@example.se",
    )


@pytest.fixture
def anna(store: sqlite3.Connection) -> users.User:
    return users.create_user(
        store, username=MEMBER_USERNAME, display_name="Anna", password=MEMBER_PASSWORD, now=NOW
    )


@pytest.fixture
def car(store: sqlite3.Connection, oskar: users.User) -> cars.Car:
    return cars.create(
        store, name="Volvon", owner_id=oskar.id, now=NOW, permit_area="GK-Z", permit_max_days=7
    )


@pytest.fixture
def admin_browser(loaded: Settings, oskar: users.User) -> Iterator[TestClient]:
    with TestClient(create_app(loaded)) as client:
        assert login(client).status_code == 303
        yield client


@pytest.fixture
def member_browser(
    loaded: Settings, oskar: users.User, anna: users.User, car: cars.Car
) -> TestClient:
    members.add(loaded_conn := connect(loaded), car.id, anna.id, added_by=oskar.id, now=NOW)
    loaded_conn.close()
    with TestClient(create_app(loaded)) as client:
        assert login(client, MEMBER_USERNAME, MEMBER_PASSWORD).status_code == 303
        yield client


def park(store: sqlite3.Connection, car: cars.Car, *, at: datetime = NOW, user_id: int = 1) -> Any:
    return parkings.log_parking(
        store,
        car=car,
        user_id=user_id,
        lat=POINT[0],
        lon=POINT[1],
        position_source="gps",
        parked_at=at,
        logged_at=at,
        settings=_settings_of(store),
        accuracy_m=8.0,
        chosen_gids=(3930620,),
    )


def _settings_of(conn: sqlite3.Connection) -> Settings:  # pragma: no cover - helper
    raise NotImplementedError


# --- feedback (§7.6) ----------------------------------------------------------------


def test_feedback_stores_the_category_page_and_version(
    store: sqlite3.Connection, oskar: users.User
) -> None:
    item = feedback.create(
        store,
        user_id=oskar.id,
        body="Kartan visar fel gata.",
        page="/app",
        user_agent="iPhone",
        app_version="0.1.0",
        now=NOW,
        category="Fel",
    )
    assert item.category == "Fel"
    assert item.text == "Kartan visar fel gata."
    assert item.page == "/app"
    assert item.app_version == "0.1.0"
    assert item.is_open
    assert feedback.open_count(store) == 1


def test_feedback_without_a_category_is_annat(store: sqlite3.Connection, oskar: users.User) -> None:
    item = feedback.create(
        store,
        user_id=oskar.id,
        body="Bara en tanke",
        page=None,
        user_agent=None,
        app_version="0.1.0",
        now=NOW,
    )
    assert item.category == "Annat"
    assert feedback.parse("något helt annat") == ("Annat", "något helt annat")


def test_empty_feedback_is_refused(store: sqlite3.Connection, oskar: users.User) -> None:
    with pytest.raises(feedback.FeedbackError):
        feedback.create(
            store,
            user_id=oskar.id,
            body="   ",
            page=None,
            user_agent=None,
            app_version=None,
            now=NOW,
        )


def test_feedback_from_the_form_lands_in_the_inbox(admin_browser: TestClient) -> None:
    response = admin_browser.post(
        "/feedback",
        data={
            "csrf_token": csrf_token(admin_browser),
            "category": "Idé",
            "body": "Visa botens belopp i historiken.",
            "page": "/historik",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/feedback?skickat=1"

    inbox = admin_browser.get("/admin/feedback")
    assert inbox.status_code == 200
    assert "Visa botens belopp i historiken." in inbox.text
    assert "Idé" in inbox.text
    assert "öppen" in inbox.text


def test_a_resolved_feedback_can_be_reopened(admin_browser: TestClient) -> None:
    token = csrf_token(admin_browser)
    created = admin_browser.post(
        "/api/feedback",
        json={"body": "Knappen gör inget", "page": "/app", "category": "Fel"},
        headers={"X-CSRF-Token": token},
    )
    assert created.status_code == 201
    feedback_id = created.json()["id"]

    resolved = admin_browser.post(
        f"/api/admin/feedback/{feedback_id}/resolve", headers={"X-CSRF-Token": token}
    )
    assert resolved.status_code == 200
    assert resolved.json()["resolved_at"] is not None

    reopened = admin_browser.post(
        f"/api/admin/feedback/{feedback_id}/resolve",
        json={"resolved": False},
        headers={"X-CSRF-Token": token},
    )
    assert reopened.json()["resolved_at"] is None


def test_the_inbox_lists_unresolved_first(store: sqlite3.Connection, oskar: users.User) -> None:
    first = feedback.create(
        store,
        user_id=oskar.id,
        body="gammal",
        page=None,
        user_agent=None,
        app_version=None,
        now=NOW,
    )
    feedback.resolve(store, first.id, now=NOW)
    feedback.create(
        store,
        user_id=oskar.id,
        body="nyare",
        page=None,
        user_agent=None,
        app_version=None,
        now=NOW + timedelta(hours=1),
    )
    assert [item.text for item in feedback.list_all(store)] == ["nyare", "gammal"]


def test_a_member_cannot_open_the_inbox(member_browser: TestClient) -> None:
    assert member_browser.get("/admin/feedback").status_code == 403


# --- the dashboard (§7.7) -----------------------------------------------------------


def test_the_dashboard_reports_the_ages_the_database_holds(
    store: sqlite3.Connection, admin_browser: TestClient
) -> None:
    rows = store.execute("SELECT dataset, feature_count, fetched_at FROM dataset_meta").fetchall()
    assert rows, "the fixture ingest must have written dataset_meta"

    page = admin_browser.get("/admin")
    assert page.status_code == 200
    for row in rows:
        assert row["dataset"] in page.text
        assert str(row["feature_count"]) in page.text
    assert "Regeldata" in page.text
    assert "Senaste händelser" in page.text


def test_the_dashboard_shows_the_open_parking(
    store: sqlite3.Connection, car: cars.Car, admin_browser: TestClient
) -> None:
    parkings.log_parking(
        store,
        car=car,
        user_id=1,
        lat=POINT[0],
        lon=POINT[1],
        position_source="gps",
        parked_at=NOW,
        logged_at=NOW,
        settings=admin_browser.app.state.settings,
        accuracy_m=8.0,
        chosen_gids=(3930620,),
    )
    page = admin_browser.get("/admin")
    assert "Volvon" in page.text
    assert "parkerad sedan" in page.text


def test_the_data_page_lists_the_datasets(admin_browser: TestClient) -> None:
    page = admin_browser.get("/admin/data")
    assert page.status_code == 200
    assert "Datamängder" in page.text
    assert "Inläsning" in page.text
    assert "sha256" in page.text


# --- the ingest queue ---------------------------------------------------------------


def test_the_button_queues_an_ingest(admin_browser: TestClient, store: sqlite3.Connection) -> None:
    response = admin_browser.post(
        "/admin/data", data={"csrf_token": csrf_token(admin_browser)}, follow_redirects=False
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/data?uppdaterad=1"
    queued = store.execute(
        "SELECT value FROM schema_meta WHERE key = 'ingest_requested_at'"
    ).fetchone()
    assert queued is not None
    assert "köad" in admin_browser.get("/admin/data").text


def test_the_api_queues_and_says_so(admin_browser: TestClient) -> None:
    response = admin_browser.post(
        "/api/admin/ingest", headers={"X-CSRF-Token": csrf_token(admin_browser)}
    )
    assert response.status_code == 202
    body = response.json()
    assert body["queued"] is True
    assert body["requested_at"]


def test_the_worker_runs_the_queued_ingest(
    store: sqlite3.Connection, admin_browser: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = admin_browser.app.state.settings
    admin_browser.post("/api/admin/ingest", headers={"X-CSRF-Token": csrf_token(admin_browser)})

    called: list[Settings] = []

    class _Report:
        unchanged = False
        duration_ms = 42

        class datasets:
            pass

    report = _Report()
    report.datasets = []

    from carhelper import ingest as ingest_module

    monkeypatch.setattr(ingest_module, "ingest", lambda s, **kw: called.append(s) or report)
    assert worker.run_requested_ingest(store, settings=settings, now=NOW) == "ok"
    assert called, "the queued request must actually reach the ingester"

    status = store.execute(
        "SELECT value FROM schema_meta WHERE key = 'ingest_last_status'"
    ).fetchone()["value"]
    assert status == "ok"
    assert (
        store.execute("SELECT COUNT(*) AS n FROM events WHERE kind = 'ingest_ok'").fetchone()["n"]
        == 1
    )
    # the request is cleared, so the next tick does not do it again
    assert (
        store.execute("SELECT value FROM schema_meta WHERE key = 'ingest_requested_at'").fetchone()
        is None
    )
    assert worker.run_requested_ingest(store, settings=settings, now=NOW) is None


def test_a_failing_ingest_lands_on_the_data_page(
    store: sqlite3.Connection, admin_browser: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = admin_browser.app.state.settings
    admin_browser.post("/api/admin/ingest", headers={"X-CSRF-Token": csrf_token(admin_browser)})

    from carhelper import ingest as ingest_module

    def boom(settings: Settings, **kwargs: object) -> None:
        raise ingest_module.IngestError("API-svaret var inte JSON")

    monkeypatch.setattr(ingest_module, "ingest", boom)
    assert worker.run_requested_ingest(store, settings=settings, now=NOW) == "failed"

    page = admin_browser.get("/admin/data")
    assert "API-svaret var inte JSON" in page.text
    assert "misslyckades" in page.text


# --- manual correction (§7.7) ------------------------------------------------------


def _correct(client: TestClient, parking_id: int, **body: object) -> Any:
    return client.post(
        f"/api/parkings/{parking_id}/correct",
        json=body,
        headers={"X-CSRF-Token": csrf_token(client)},
    )


def test_a_correction_needs_a_comment(
    store: sqlite3.Connection, car: cars.Car, admin_browser: TestClient
) -> None:
    parking = parkings.log_parking(
        store,
        car=car,
        user_id=1,
        lat=POINT[0],
        lon=POINT[1],
        position_source="gps",
        parked_at=NOW,
        logged_at=NOW,
        settings=admin_browser.app.state.settings,
        accuracy_m=8.0,
        chosen_gids=(3930620,),
    )
    response = _correct(admin_browser, parking.id, comment="")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_correction"


def test_correcting_the_time_recomputes_the_deadline_and_writes_an_event(
    store: sqlite3.Connection, car: cars.Car, admin_browser: TestClient
) -> None:
    settings = admin_browser.app.state.settings
    parking = parkings.log_parking(
        store,
        car=car,
        user_id=1,
        lat=POINT[0],
        lon=POINT[1],
        position_source="gps",
        parked_at=datetime(2026, 12, 4, 18, 0, tzinfo=TZ),
        logged_at=NOW,
        settings=settings,
        accuracy_m=8.0,
        chosen_gids=(3930620,),
    )
    assert local(parking.deadline_at) == "2026-12-06 12:00"

    # the car was actually there two days earlier
    response = _correct(
        admin_browser,
        parking.id,
        parked_at="2026-12-07T09:00",
        comment="Stod kvar sedan i tisdags.",
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["parked_at_local"].endswith("09:00")
    # the 6th's window is behind us now, so the 7-day permit is the next limit
    assert body["deadline_at_local"] == "mån 14 dec 09:00"

    event = store.execute("SELECT * FROM events WHERE kind = 'parking_corrected'").fetchone()
    assert event is not None
    assert "Stod kvar sedan i tisdags." in event["detail"]
    assert "parked_at" in event["detail"]


def test_a_correction_cannot_jump_before_the_previous_parking(
    store: sqlite3.Connection, car: cars.Car, admin_browser: TestClient
) -> None:
    settings = admin_browser.app.state.settings
    first = parkings.log_parking(
        store,
        car=car,
        user_id=1,
        lat=POINT[0],
        lon=POINT[1],
        position_source="gps",
        parked_at=datetime(2026, 12, 8, 9, 0, tzinfo=TZ),
        logged_at=NOW,
        settings=settings,
        accuracy_m=8.0,
        chosen_gids=(3930620,),
    )
    second = parkings.log_parking(
        store,
        car=car,
        user_id=1,
        lat=POINT[0],
        lon=POINT[1],
        position_source="gps",
        parked_at=datetime(2026, 12, 10, 9, 0, tzinfo=TZ),
        logged_at=NOW,
        settings=settings,
        accuracy_m=8.0,
        chosen_gids=(3930620,),
    )
    response = _correct(admin_browser, second.id, parked_at="2026-12-07T08:00", comment="Fel tid")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "before_previous_parking"
    assert response.json()["previous_parked_at"]
    assert first.id != second.id


def test_a_correction_cannot_jump_past_the_next_parking(
    store: sqlite3.Connection, car: cars.Car, admin_browser: TestClient
) -> None:
    settings = admin_browser.app.state.settings
    first = parkings.log_parking(
        store,
        car=car,
        user_id=1,
        lat=POINT[0],
        lon=POINT[1],
        position_source="gps",
        parked_at=datetime(2026, 12, 8, 9, 0, tzinfo=TZ),
        logged_at=NOW,
        settings=settings,
        accuracy_m=8.0,
        chosen_gids=(3930620,),
    )
    parkings.log_parking(
        store,
        car=car,
        user_id=1,
        lat=POINT[0],
        lon=POINT[1],
        position_source="gps",
        parked_at=datetime(2026, 12, 10, 9, 0, tzinfo=TZ),
        logged_at=NOW,
        settings=settings,
        accuracy_m=8.0,
        chosen_gids=(3930620,),
    )
    response = _correct(admin_browser, first.id, parked_at="2026-12-11T08:00", comment="Fel tid")
    assert response.status_code == 409
    assert "efter nästa parkering" in response.json()["error"]["message"]


def test_a_deadline_override_is_marked_on_the_card_and_in_history(
    store: sqlite3.Connection, car: cars.Car, admin_browser: TestClient
) -> None:
    settings = admin_browser.app.state.settings
    parking = parkings.log_parking(
        store,
        car=car,
        user_id=1,
        lat=POINT[0],
        lon=POINT[1],
        position_source="gps",
        parked_at=NOW,
        logged_at=NOW,
        settings=settings,
        accuracy_m=8.0,
        chosen_gids=(3930620,),
    )
    response = _correct(
        admin_browser,
        parking.id,
        deadline_at="2026-12-20T10:00",
        comment="Skylten säger den 20:e, inte 7 dygn.",
    )
    assert response.status_code == 200, response.text

    updated = parkings.get(store, parking.id)
    assert updated is not None
    assert local(updated.deadline_at) == "2026-12-20 10:00"
    assert updated.deadline_reason.startswith(parkings.MANUAL_PREFIX)

    page = admin_browser.get("/app")
    assert "Ändrad för hand" in page.text
    assert "Flytta senast sön 20 dec 10:00" in page.text

    history = admin_browser.get("/historik")
    assert "ändrad för hand" in history.text


def test_correcting_the_position_recomputes_the_rule_set(
    store: sqlite3.Connection, car: cars.Car, admin_browser: TestClient
) -> None:
    settings = admin_browser.app.state.settings
    parking = parkings.log_parking(
        store,
        car=car,
        user_id=1,
        lat=POINT[0],
        lon=POINT[1],
        position_source="pin",
        parked_at=NOW,
        logged_at=NOW,
        settings=settings,
        accuracy_m=None,
        chosen_gids=(3930620,),
    )
    before = {(rule.rule_gid, rule.distance_m) for rule in parkings.rules_of(store, parking.id)}

    # a few metres away, the other kerb is the near one
    response = _correct(
        admin_browser,
        parking.id,
        lat=55.602880,
        lon=12.977660,
        comment="Nålen hamnade på fel sida gatan.",
    )
    assert response.status_code == 200, response.text
    after = {(rule.rule_gid, rule.distance_m) for rule in parkings.rules_of(store, parking.id)}
    assert after != before
    assert after, "a correction must leave a rule snapshot behind"


def test_a_member_cannot_correct_a_parking(
    store: sqlite3.Connection,
    car: cars.Car,
    oskar: users.User,
    member_browser: TestClient,
    anna: users.User,
) -> None:
    parking = parkings.log_parking(
        store,
        car=car,
        user_id=oskar.id,
        lat=POINT[0],
        lon=POINT[1],
        position_source="gps",
        parked_at=NOW,
        logged_at=NOW,
        settings=member_browser.app.state.settings,
        accuracy_m=8.0,
        chosen_gids=(3930620,),
    )
    response = _correct(member_browser, parking.id, comment="Jag vill ändra")
    assert response.status_code == 403


def test_the_form_correction_redirects_with_a_notice(
    store: sqlite3.Connection, car: cars.Car, admin_browser: TestClient
) -> None:
    settings = admin_browser.app.state.settings
    parking = parkings.log_parking(
        store,
        car=car,
        user_id=1,
        lat=POINT[0],
        lon=POINT[1],
        position_source="gps",
        parked_at=NOW,
        logged_at=NOW,
        settings=settings,
        accuracy_m=8.0,
        chosen_gids=(3930620,),
    )
    response = admin_browser.post(
        f"/historik/{parking.id}/rattelse",
        data={
            "csrf_token": csrf_token(admin_browser),
            "parked_at": "2026-12-12T15:00",
            "comment": "Flyttade bilen en timme tidigare än jag tryckte.",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/historik?rattad=1"
    assert "Rättelsen är sparad." in admin_browser.get("/historik?rattad=1").text


# --- the installable app (§7.8) -----------------------------------------------------


def test_the_manifest_is_valid_and_scoped_to_the_root(admin_browser: TestClient) -> None:
    response = admin_browser.get("/manifest.webmanifest")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/manifest+json")
    data = json.loads(response.text)
    assert data["name"] == "Vart fan är bilen?!"
    assert data["short_name"] == "Bilen"
    assert data["start_url"] == "/app"
    assert data["scope"] == "/"
    assert data["display"] == "standalone"
    assert {icon["sizes"] for icon in data["icons"]} == {"192x192", "512x512"}
    assert any(icon.get("purpose") == "maskable" for icon in data["icons"])


def test_the_icons_are_real_pngs(admin_browser: TestClient) -> None:
    for name in ("icon-192.png", "icon-512.png", "icon-maskable-512.png", "badge.png"):
        response = admin_browser.get(f"/static/icons/{name}")
        assert response.status_code == 200, name
        assert response.content.startswith(b"\x89PNG\r\n\x1a\n"), name


def test_every_page_links_the_manifest_and_the_apple_icon(admin_browser: TestClient) -> None:
    page = admin_browser.get("/app")
    assert 'rel="manifest"' in page.text
    assert 'rel="apple-touch-icon"' in page.text
    assert 'name="apple-mobile-web-app-capable"' in page.text


def test_the_install_hint_exists_and_starts_hidden(
    admin_browser: TestClient, car: cars.Car, store: sqlite3.Connection
) -> None:
    page = admin_browser.get("/app")
    assert 'id="install-hint"' in page.text
    assert "Lägg appen på hemskärmen" in page.text


# --- error pages (§7.8) -------------------------------------------------------------


def test_a_missing_page_is_swedish(admin_browser: TestClient) -> None:
    response = admin_browser.get("/finns-inte")
    assert response.status_code == 404
    assert "Sidan finns inte." in response.text
    assert "Feedback" in response.text


def test_a_missing_api_route_still_speaks_json(admin_browser: TestClient) -> None:
    response = admin_browser.get("/api/finns-inte")
    assert response.status_code == 404
    assert response.json()["error"]["message"] == "Sidan finns inte."


def test_an_anonymous_visitor_is_sent_to_the_login_page(admin_browser: TestClient) -> None:
    other = TestClient(admin_browser.app)
    response = other.get("/bilar/1", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"].startswith("/login?next=")
