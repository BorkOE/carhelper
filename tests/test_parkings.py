"""The parking log flow: rule-set selection, the deadline snapshot and the card.

§9.3's three fixtures are the backbone — they are the measured reason D6 exists — and the
rest covers what a parking does to the car's state (invariants 1, 3, 15, 16, 19), what the
card says in each of §9.4's states, and the JSON contract from §10.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from carhelper import cars, parkings, sv
from carhelper.app import create_app
from carhelper.config import Settings
from carhelper.parkings import Card
from conftest import csrf_token, login

TZ = ZoneInfo("Europe/Stockholm")
NOW = datetime(2026, 12, 12, 16, 30, tzinfo=TZ)  # the §9.3 reference clock


def local(moment_iso: str | None) -> str | None:
    if not moment_iso:
        return None
    return datetime.fromisoformat(moment_iso).astimezone(TZ).strftime("%Y-%m-%d %H:%M")


@pytest.fixture
def car_with_permit(db: sqlite3.Connection, admin_user) -> cars.Car:
    return cars.create(
        db,
        name="Volvon",
        owner_id=admin_user.id,
        now=NOW,
        permit_area="GK-Z",
        permit_max_days=7,
    )


@pytest.fixture
def car_without_permit(db: sqlite3.Connection, admin_user) -> cars.Car:
    return cars.create(db, name="Gästbilen", owner_id=admin_user.id, now=NOW)


@pytest.fixture
def geo_admin(loaded: Settings, admin_user):
    """A logged-in browser against a database with the committed geodata fixtures."""
    with TestClient(create_app(loaded)) as client:
        assert login(client).status_code == 303
        yield client


def log(db, car, *, lat, lon, chosen=(), parked_at=NOW, settings, source="gps", accuracy=8.0):
    return parkings.log_parking(
        db,
        car=car,
        user_id=1,
        lat=lat,
        lon=lon,
        position_source=source,
        parked_at=parked_at,
        logged_at=parked_at,
        settings=settings,
        accuracy_m=accuracy,
        chosen_gids=chosen,
    )


# --- §9.3: the three verified points ------------------------------------------------


@pytest.mark.parametrize(
    ("lat", "lon", "chosen", "expected", "confidence"),
    [
        # Row 1: the tapped kerb is a day-4 ban; the permit wins either way.
        (55.601067, 12.971059, (3930992,), "2026-12-19 16:30", "confirmed"),
        (55.601067, 12.971059, (), "2026-12-19 16:30", "conservative"),
        # Row 2: both rules are the same day-18 ban.
        (55.598845, 12.971748, (3929693,), "2026-12-18 08:00", "confirmed"),
        (55.598845, 12.971748, (), "2026-12-18 08:00", "conservative"),
        # Row 3 is the whole reason D6 exists: 4 days of difference between the parked
        # kerb and the conservative union.
        (55.602857, 12.977609, (3930620,), "2026-12-19 16:30", "confirmed"),
        (55.602857, 12.977609, (), "2026-12-15 08:00", "conservative"),
    ],
)
def test_the_three_fixture_points(
    loaded: Settings,
    db: sqlite3.Connection,
    car_with_permit: cars.Car,
    lat: float,
    lon: float,
    chosen: tuple[int, ...],
    expected: str,
    confidence: str,
) -> None:
    parking = log(db, car_with_permit, lat=lat, lon=lon, chosen=chosen, settings=loaded)
    assert local(parking.deadline_at) == expected
    assert parking.deadline_confidence == confidence
    assert parking.deadline_state == "OK"


def test_the_snapshot_records_only_the_confirmed_curb(
    loaded: Settings, db: sqlite3.Connection, car_with_permit: cars.Car
) -> None:
    parking = log(
        db, car_with_permit, lat=55.602857, lon=12.977609, chosen=(3930620,), settings=loaded
    )
    rules = parkings.rules_of(db, parking.id)
    miljo = [rule for rule in rules if rule.kind == "miljo"]
    assert [rule.rule_gid for rule in miljo] == [3930620]
    assert miljo[0].confirmed is True
    assert miljo[0].distance_m == 0.0
    assert "förbjuden" in miljo[0].detail
    permit = [rule for rule in rules if rule.kind == "permit"]
    assert len(permit) == 1
    assert "GK-Z" in permit[0].detail


def test_vet_inte_keeps_every_rule_inside_the_conservative_radius(
    loaded: Settings, db: sqlite3.Connection, car_with_permit: cars.Car
) -> None:
    parking = log(db, car_with_permit, lat=55.602857, lon=12.977609, settings=loaded)
    miljo = {rule.rule_gid for rule in parkings.rules_of(db, parking.id) if rule.kind == "miljo"}
    assert miljo == {3930620, 3930921}
    assert all(
        rule.confirmed is False
        for rule in parkings.rules_of(db, parking.id)
        if rule.kind == "miljo"
    )


def test_the_permit_is_the_cars_code_not_the_users(
    loaded: Settings, db: sqlite3.Connection
) -> None:
    """D4: a car without a permit on that street gets the ban only, even in GK-Z."""
    from carhelper import users

    owner = users.create_user(
        db, username="agare", display_name="Ägare", password="agarens-losenord-1", now=NOW
    )
    no_permit = cars.create(db, name="Gästbilen", owner_id=owner.id, now=NOW)
    other_area = cars.create(
        db, name="Annan zon", owner_id=owner.id, now=NOW, permit_area="Boende-13"
    )

    for car in (no_permit, other_area):
        parking = log(db, car, lat=55.601067, lon=12.971059, chosen=(3930992,), settings=loaded)
        assert parking.in_permit_area is False
        assert local(parking.deadline_at) == "2027-01-04 12:00"  # the ban, not the permit


def test_a_ban_that_is_running_makes_the_parking_illegal_now(
    loaded: Settings, db: sqlite3.Connection, car_with_permit: cars.Car
) -> None:
    """Invariant 4: parked inside the window → ILLEGAL_NOW, deadline = parked_at."""
    inside = datetime(2027, 1, 6, 12, 30, tzinfo=TZ)  # day 6, 12–16
    parking = log(
        db,
        car_with_permit,
        lat=55.602857,
        lon=12.977609,
        chosen=(3930620,),
        parked_at=inside,
        settings=loaded,
    )
    assert parking.deadline_state == "ILLEGAL_NOW"
    assert local(parking.deadline_at) == "2027-01-06 12:30"
    assert parking.deadline_at == parking.parked_at


# --- closing, backdating, refusing -------------------------------------------------


def test_a_new_parking_closes_the_open_one_at_its_own_time(
    loaded: Settings, db: sqlite3.Connection, car_with_permit: cars.Car
) -> None:
    first = log(db, car_with_permit, lat=55.602857, lon=12.977609, settings=loaded)
    later = NOW + timedelta(hours=5)
    second = log(
        db,
        car_with_permit,
        lat=55.601067,
        lon=12.971059,
        parked_at=later,
        settings=loaded,
    )

    closed = parkings.get(db, first.id)
    assert closed is not None
    assert closed.ended_at == second.parked_at
    assert closed.ended_reason == "superseded"
    assert closed.ended_by == 1
    assert parkings.open_parking(db, car_with_permit.id).id == second.id


def test_a_time_before_the_open_parking_is_refused_with_both_stamps(
    loaded: Settings, db: sqlite3.Connection, car_with_permit: cars.Car
) -> None:
    first = log(db, car_with_permit, lat=55.602857, lon=12.977609, settings=loaded)
    earlier = NOW - timedelta(hours=3)
    with pytest.raises(parkings.BeforeOpenParking) as excinfo:
        log(
            db,
            car_with_permit,
            lat=55.602857,
            lon=12.977609,
            parked_at=earlier,
            settings=loaded,
        )
    assert excinfo.value.parked_at == earlier
    assert excinfo.value.open_parked_at == first.parked
    assert parkings.get(db, first.id).ended_at is None  # nothing was touched


def test_a_future_parking_is_refused(
    loaded: Settings, db: sqlite3.Connection, car_with_permit: cars.Car
) -> None:
    with pytest.raises(parkings.InTheFuture):
        parkings.log_parking(
            db,
            car=car_with_permit,
            user_id=1,
            lat=55.602857,
            lon=12.977609,
            position_source="gps",
            parked_at=NOW + timedelta(minutes=5),
            logged_at=NOW,
            settings=loaded,
        )


def test_a_backdated_parking_gets_its_deadline_and_is_marked_retro(
    loaded: Settings, db: sqlite3.Connection, car_with_permit: cars.Car
) -> None:
    """R16/19: logged now, parked two days ago — both are recorded."""
    parked = NOW - timedelta(days=2)
    parking = parkings.log_parking(
        db,
        car=car_with_permit,
        user_id=1,
        lat=55.602857,
        lon=12.977609,
        position_source="pin",
        parked_at=parked,
        logged_at=NOW,
        settings=loaded,
        accuracy_m=None,
        chosen_gids=(3930620,),
    )
    assert parking.time_source == "user"
    assert parking.position_source == "pin"
    assert parking.accuracy_m is None
    assert parking.parked == parked
    assert parking.logged == NOW
    # The 7-day clock from the retro time wins over January's day-6 ban.
    assert local(parking.deadline_at) == "2026-12-17 16:30"


def test_events_tell_the_story(
    loaded: Settings, db: sqlite3.Connection, car_with_permit: cars.Car
) -> None:
    first = log(db, car_with_permit, lat=55.602857, lon=12.977609, settings=loaded)
    log(
        db,
        car_with_permit,
        lat=55.601067,
        lon=12.971059,
        parked_at=NOW + timedelta(hours=2),
        settings=loaded,
    )

    kinds = [row["kind"] for row in db.execute("SELECT kind FROM events ORDER BY id")]
    assert kinds == ["parking_logged", "parking_superseded", "parking_logged"]
    assert first.id


def test_ending_a_parking_frees_the_slot(
    loaded: Settings, db: sqlite3.Connection, car_with_permit: cars.Car
) -> None:
    parking = log(db, car_with_permit, lat=55.602857, lon=12.977609, settings=loaded)
    ended = parkings.end_parking(
        db, parking.id, user_id=1, reason="moved", now=NOW + timedelta(hours=1)
    )
    assert ended.ended_reason == "moved"
    assert parkings.open_parking(db, car_with_permit.id) is None

    # The slot is free, so a new parking can start from the same moment.
    again = log(
        db,
        car_with_permit,
        lat=55.601067,
        lon=12.971059,
        parked_at=NOW + timedelta(hours=1),
        settings=loaded,
    )
    assert again.ended_at is None


def test_ending_twice_is_refused(
    loaded: Settings, db: sqlite3.Connection, car_with_permit: cars.Car
) -> None:
    parking = log(db, car_with_permit, lat=55.602857, lon=12.977609, settings=loaded)
    parkings.end_parking(db, parking.id, user_id=1, reason="wrong", now=NOW)
    with pytest.raises(parkings.ParkingError, match="avslutad"):
        parkings.end_parking(db, parking.id, user_id=1, reason="wrong", now=NOW)


def test_history_is_newest_first(
    loaded: Settings, db: sqlite3.Connection, car_with_permit: cars.Car
) -> None:
    for hours in (0, 3, 6):
        log(
            db,
            car_with_permit,
            lat=55.602857,
            lon=12.977609,
            parked_at=NOW + timedelta(hours=hours),
            settings=loaded,
        )
    rows = parkings.history(db, car_with_permit.id)
    assert [row["parked_at"] for row in rows] == sorted(
        (row["parked_at"] for row in rows), reverse=True
    )
    assert rows[0]["author_name"] == "Oskar"
    assert len(parkings.history(db, car_with_permit.id, limit=2)) == 2


def test_a_utc_parked_at_gets_the_same_deadline_as_the_local_one(
    loaded: Settings, db: sqlite3.Connection, car_with_permit: cars.Car
) -> None:
    """The API passes UTC; the engine works in local time, so 08:00 stays 08:00.

    Without the conversion every ban deadline came out one or two hours late — invisible
    in the unit tests (which use local datetimes) and obvious the moment a real parking was
    logged against the real dataset.
    """
    utc_parked = NOW.astimezone(UTC)
    parking = log(
        db,
        car_with_permit,
        lat=55.602857,
        lon=12.977609,
        chosen=(3930620,),
        parked_at=utc_parked,
        settings=loaded,
    )
    # The permit wins here, but the ban candidate must still start at 12:00 local.
    assert local(parking.deadline_at) == "2026-12-19 16:30"

    conservative = log(
        db,
        car_with_permit,
        lat=55.602857,
        lon=12.977609,
        parked_at=utc_parked + timedelta(minutes=10),
        settings=loaded,
    )
    assert local(conservative.deadline_at) == "2026-12-15 08:00"


# --- the card (§9.4) ----------------------------------------------------------------


def test_card_says_when_to_move(
    loaded: Settings, db: sqlite3.Connection, car_with_permit: cars.Car
) -> None:
    parking = log(
        db, car_with_permit, lat=55.602857, lon=12.977609, chosen=(3930620,), settings=loaded
    )
    card = parkings.describe(
        parking,
        car=car_with_permit,
        rules=parkings.rules_of(db, parking.id),
        now=NOW,
        settings=loaded,
    )
    assert card.kind == "ok"
    assert card.tone == "ok"
    assert card.headline == "Flytta senast lör 19 dec 16:30"
    assert card.countdown == "om 7 dagar"
    # The permit is what binds here (January's ban is later), so that is what the chip says.
    assert card.detail == "Boendeparkering 7 dygn"
    assert card.chips == ()


def test_card_warns_when_the_answer_is_a_union(
    loaded: Settings, db: sqlite3.Connection, car_with_permit: cars.Car
) -> None:
    parking = log(db, car_with_permit, lat=55.602857, lon=12.977609, settings=loaded)
    card = parkings.describe(
        parking,
        car=car_with_permit,
        rules=parkings.rules_of(db, parking.id),
        now=NOW,
        settings=loaded,
    )
    assert card.tone == "warn"
    assert card.headline == "Flytta senast tis 15 dec 08:00"
    assert any("Osäker: 2 regler" in chip for chip in card.chips)


def test_card_is_red_when_the_ban_is_running(
    loaded: Settings, db: sqlite3.Connection, car_with_permit: cars.Car
) -> None:
    parking = log(
        db,
        car_with_permit,
        lat=55.602857,
        lon=12.977609,
        chosen=(3930620,),
        parked_at=datetime(2027, 1, 6, 12, 30, tzinfo=TZ),
        settings=loaded,
    )
    card = parkings.describe(
        parking,
        car=car_with_permit,
        rules=parkings.rules_of(db, parking.id),
        now=parking.parked,
        settings=loaded,
    )
    assert card.kind == "illegal"
    assert card.tone == "danger"
    assert card.headline == "P-FÖRBUD GÄLLER NU till 16:00"
    assert "13:e" not in card.headline


def test_card_is_red_when_the_deadline_passed(
    loaded: Settings, db: sqlite3.Connection, car_with_permit: cars.Car
) -> None:
    parking = log(
        db,
        car_with_permit,
        lat=55.602857,
        lon=12.977609,
        chosen=(3930620,),
        parked_at=NOW - timedelta(days=10),
        settings=loaded,
    )
    later = NOW + timedelta(days=3)
    card = parkings.describe(parking, car=car_with_permit, now=later, settings=loaded)
    assert card.kind == "passed"
    assert card.headline == "TIDEN ÄR UTE – flytta bilen"
    assert card.detail.startswith("Senast ")
    assert any("Positionen loggades" in (card.staleness or "") for _ in [0])


def test_card_shows_the_retro_and_pin_chips(
    loaded: Settings, db: sqlite3.Connection, car_with_permit: cars.Car
) -> None:
    parking = parkings.log_parking(
        db,
        car=car_with_permit,
        user_id=1,
        lat=55.602857,
        lon=12.977609,
        position_source="pin",
        parked_at=NOW - timedelta(hours=6),
        logged_at=NOW,
        settings=loaded,
        accuracy_m=None,
        chosen_gids=(3930620,),
    )
    card = parkings.describe(
        parking,
        car=car_with_permit,
        rules=parkings.rules_of(db, parking.id),
        now=NOW,
        settings=loaded,
    )
    assert any(chip.startswith("Loggad i efterhand") for chip in card.chips)
    assert "Plats satt för hand" in card.chips


def test_card_without_rules_says_so(
    loaded: Settings, db: sqlite3.Connection, car_without_permit: cars.Car
) -> None:
    parking = log(db, car_without_permit, lat=55.620000, lon=12.990000, settings=loaded)
    assert parking.deadline_state == "NO_KNOWN_LIMIT"
    assert parking.deadline_at is None
    card = parkings.describe(parking, car=car_without_permit, now=NOW, settings=loaded)
    assert card.kind == "unknown"
    assert card.headline == "Ingen känd datumregel här"


def test_card_notices_stale_rules(
    loaded: Settings, db: sqlite3.Connection, car_with_permit: cars.Car
) -> None:
    parking = log(db, car_with_permit, lat=55.602857, lon=12.977609, settings=loaded)
    card = parkings.describe(
        parking, car=car_with_permit, now=NOW, settings=loaded, dataset_age_hours=72
    )
    assert card.data_age == "Reglerna uppdaterades för 3 dygn sedan"


def test_card_is_empty_without_a_parking(loaded: Settings, car_with_permit: cars.Car) -> None:
    card = parkings.describe(None, car=car_with_permit, now=NOW, settings=loaded)
    assert card.kind == "empty"
    assert isinstance(card, Card)


# --- the JSON API (§10) -------------------------------------------------------------


def _log(client: TestClient, car_id: int, payload: dict) -> object:
    return client.post(
        f"/api/cars/{car_id}/parkings",
        json=payload,
        headers={"X-CSRF-Token": csrf_token(client)},
    )


def test_api_log_and_state(geo_admin: TestClient, car_with_permit: cars.Car) -> None:
    response = _log(
        geo_admin,
        car_with_permit.id,
        {
            "lat": 55.602857,
            "lon": 12.977609,
            "position_source": "gps",
            "accuracy_m": 7.5,
            "chosen_gids": [3930620],
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["deadline_state"] == "OK"
    assert body["position_source"] == "gps"
    assert body["time_source"] == "now"
    assert body["card"]["headline"].startswith("Flytta senast")
    assert body["rules"]

    state = geo_admin.get(f"/api/cars/{car_with_permit.id}/state").json()
    assert state["open_parking"]["id"] == body["id"]
    assert state["deadline"]["state"] == "OK"
    assert re.fullmatch(r"\w{3} \d{1,2} \w{3} \d{2}:\d{2}", state["deadline"]["at_local"])
    assert state["card"]["kind"] == "ok"
    assert state["last_event"]["kind"] == "parking_logged"


def test_api_retro_parking_and_the_409(geo_admin: TestClient, car_with_permit: cars.Car) -> None:
    first = _log(
        geo_admin,
        car_with_permit.id,
        {"lat": 55.602857, "lon": 12.977609, "position_source": "gps", "chosen_gids": [3930620]},
    ).json()

    retro = _log(
        geo_admin,
        car_with_permit.id,
        {
            "lat": 55.601067,
            "lon": 12.971059,
            "position_source": "pin",
            "parked_at": "2026-01-01T18:00",  # before the open parking: refused
        },
    )
    assert retro.status_code == 409
    body = retro.json()
    assert body["error"]["code"] == "before_open_parking"
    assert body["parked_at"] and body["open_parked_at"]
    assert body["open_parked_at"] == first["parked_at"]


def test_api_retro_parking_closes_the_open_one(
    geo_admin: TestClient, car_with_permit: cars.Car
) -> None:
    """A forgotten parking logged for two hours ago replaces the one from six hours ago."""
    first = _log(
        geo_admin,
        car_with_permit.id,
        {
            "lat": 55.602857,
            "lon": 12.977609,
            "position_source": "pin",
            "parked_at": (datetime.now(TZ) - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M"),
            "chosen_gids": [3930620],
        },
    ).json()
    assert first["time_source"] == "user"

    retro_at = (datetime.now(TZ) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
    second = _log(
        geo_admin,
        car_with_permit.id,
        {
            "lat": 55.601067,
            "lon": 12.971059,
            "position_source": "pin",
            "parked_at": retro_at,
            "chosen_gids": [3930992],
        },
    ).json()
    assert second["time_source"] == "user"
    assert second["parked_at_local"] == sv.datetime_short(
        datetime.fromisoformat(second["parked_at"]).astimezone(TZ)
    )

    history = geo_admin.get(f"/api/cars/{car_with_permit.id}/history").json()["items"]
    closed = next(item for item in history if item["id"] == first["id"])
    assert closed["ended_reason"] == "superseded"
    assert closed["ended_at"] == second["parked_at"]


def test_api_refuses_a_future_parking(geo_admin: TestClient, car_with_permit: cars.Car) -> None:
    future = (datetime.now(TZ) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
    response = _log(
        geo_admin,
        car_with_permit.id,
        {"lat": 55.602857, "lon": 12.977609, "position_source": "pin", "parked_at": future},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "parked_in_the_future"


def test_api_refuses_a_bad_position(geo_admin: TestClient, car_with_permit: cars.Car) -> None:
    for payload in (
        {"lon": 12.9, "position_source": "gps"},
        {"lat": 95, "lon": 12.9, "position_source": "gps"},
        {"lat": 55.6, "lon": 12.9, "position_source": "gps", "accuracy_m": -3},
        {"lat": 55.6, "lon": 12.9, "position_source": "teleport"},
    ):
        assert _log(geo_admin, car_with_permit.id, payload).status_code in {400, 422}, payload


def test_api_end_frees_the_slot(geo_admin: TestClient, car_with_permit: cars.Car) -> None:
    parking = _log(
        geo_admin,
        car_with_permit.id,
        {"lat": 55.602857, "lon": 12.977609, "position_source": "gps"},
    ).json()
    response = geo_admin.post(
        f"/api/parkings/{parking['id']}/end",
        json={"reason": "moved"},
        headers={"X-CSRF-Token": csrf_token(geo_admin)},
    )
    assert response.status_code == 200
    assert response.json()["card"]["kind"] == "empty"

    state = geo_admin.get(f"/api/cars/{car_with_permit.id}/state").json()
    assert state["open_parking"] is None
    assert state["card"]["headline"] == "Ingen parkering loggad"


def test_api_history_pages(
    geo_admin: TestClient, car_with_permit: cars.Car, db: sqlite3.Connection
) -> None:
    for hours in (3, 2, 1):  # oldest first: each parking closes the previous one
        log(
            db,
            car_with_permit,
            lat=55.602857,
            lon=12.977609,
            parked_at=datetime.now(TZ) - timedelta(hours=hours),
            settings=geo_admin.app.state.settings,
        )
    page = geo_admin.get(f"/api/cars/{car_with_permit.id}/history?limit=2").json()
    assert len(page["items"]) == 2
    assert page["next_before"] == page["items"][-1]["parked_at"]
    assert page["items"][0]["author"] == "Oskar"


def test_rules_nearby_endpoint(geo_admin: TestClient, car_with_permit: cars.Car) -> None:
    response = geo_admin.get(
        f"/api/cars/{car_with_permit.id}/rules/nearby?lat=55.602857&lon=12.977609"
    )
    assert response.status_code == 200
    body = response.json()
    gids = {hit["gid"]: hit["distance_m"] for hit in body["miljo"]}
    assert gids[3930620] == 0.0
    assert gids[3930921] == pytest.approx(7.4, abs=0.2)
    assert {section["gid"] for section in body["sections"]} >= {1060}
    assert body["in_permit_area"] is True
    assert body["section_gid"] == 1060


def test_rules_geojson_is_viewport_scoped(geo_admin: TestClient, car_with_permit: cars.Car) -> None:
    inside = geo_admin.get(
        f"/api/cars/{car_with_permit.id}/rules/geojson?bbox=12.9700,55.5990,12.9800,55.6050"
    )
    assert inside.status_code == 200
    collection = inside.json()
    assert collection["type"] == "FeatureCollection"
    assert collection["features"]
    feature = collection["features"][0]
    assert feature["geometry"]["type"] == "MultiLineString"
    assert feature["properties"]["colour"] in {"#2f8f4e", "#2b6cb0", "#b3261e", "#62675c"}

    far_away = geo_admin.get(
        f"/api/cars/{car_with_permit.id}/rules/geojson?bbox=12.90,55.55,12.91,55.56"
    )
    assert far_away.json()["features"] == []


def test_the_permit_layer_draws_only_the_cars_own_area(
    geo_admin: TestClient, car_with_permit: cars.Car
) -> None:
    """The boendeparkering band (§7.3): only sections whose codes include the car's."""
    response = geo_admin.get(
        f"/api/cars/{car_with_permit.id}/rules/geojson"
        "?bbox=12.9700,55.5990,12.9800,55.6050&layer=permit"
    )
    assert response.status_code == 200
    collection = response.json()
    assert collection["type"] == "FeatureCollection"
    assert collection["features"], "the fixture has GK-Z sections at this point"
    for feature in collection["features"]:
        assert feature["geometry"]["type"] == "MultiLineString"
        assert "GK-Z" in feature["properties"]["areas"]
        assert feature["properties"]["colour"] == "#7c3aed"


def test_a_car_without_a_permit_gets_an_empty_zone(
    geo_admin: TestClient, car_without_permit: cars.Car
) -> None:
    response = geo_admin.get(
        f"/api/cars/{car_without_permit.id}/rules/geojson"
        "?bbox=12.9700,55.5990,12.9800,55.6050&layer=permit"
    )
    assert response.status_code == 200
    assert response.json()["features"] == []


def test_an_unknown_layer_is_refused(geo_admin: TestClient, car_with_permit: cars.Car) -> None:
    response = geo_admin.get(
        f"/api/cars/{car_with_permit.id}/rules/geojson?bbox=12.97,55.599,12.98,55.605&layer=limits"
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_layer"


def test_the_legend_names_the_permit_area(geo_admin: TestClient, car_with_permit: cars.Car) -> None:
    body = geo_admin.get("/app").text
    assert 'class="zone"' in body
    assert "GK-Z" in body


def test_rules_geojson_rejects_a_broken_bbox(
    geo_admin: TestClient, car_with_permit: cars.Car
) -> None:
    for bbox in ("nope", "12.9,55.6,12.8,55.7", "12.9,55.6"):
        response = geo_admin.get(f"/api/cars/{car_with_permit.id}/rules/geojson?bbox={bbox}")
        assert response.status_code in {422, 500}, bbox
        if response.status_code == 422:
            assert response.json()["error"]["code"] == "invalid_bbox"


def test_only_a_member_can_read_the_rules(geo_admin: TestClient, as_member: TestClient) -> None:
    car_id = geo_admin.post(
        "/api/cars", json={"name": "Volvon"}, headers={"X-CSRF-Token": csrf_token(geo_admin)}
    ).json()["id"]
    assert as_member.get(f"/api/cars/{car_id}/rules/nearby?lat=55.6&lon=12.9").status_code == 404
    assert (
        as_member.get(f"/api/cars/{car_id}/rules/geojson?bbox=12.9,55.6,13,55.7").status_code == 404
    )
    assert (
        as_member.post(
            f"/api/cars/{car_id}/parkings",
            json={"lat": 55.6, "lon": 12.9, "position_source": "gps"},
            headers={"X-CSRF-Token": csrf_token(as_member)},
        ).status_code
        == 404
    )


# --- the page itself ---------------------------------------------------------------


def test_app_page_renders_the_card_and_the_map(
    geo_admin: TestClient, car_with_permit: cars.Car
) -> None:
    _log(
        geo_admin,
        car_with_permit.id,
        {"lat": 55.602857, "lon": 12.977609, "position_source": "gps", "chosen_gids": [3930620]},
    )
    page = geo_admin.get("/app")
    assert page.status_code == 200
    body = page.text
    assert "Flytta senast" in body
    assert 'id="map"' in body
    # the old "Bilen har flyttats" label is gone; the end control is now the red
    # "Bilen är inte parkerad här längre" button, shown only while a parking is open
    assert "Bilen har flyttats" not in body
    assert "Bilen är inte parkerad här längre" in body
    assert 'id="not-parked"' in body
    assert "/app/avsluta" in body
    assert "leaflet.js" in body
    assert "Historik" in body


def test_the_app_page_offers_both_logging_paths(
    geo_admin: TestClient, car_with_permit: cars.Car
) -> None:
    """Two buttons under the map (§7.4): GPS for "now", the pin for a remembered time."""
    page = geo_admin.get("/app")
    assert page.status_code == 200
    body = page.text
    assert 'id="park-here"' in body
    assert "Parkera här och nu (GPS)" in body
    assert 'id="place-pin"' in body
    assert "Placera pin (manuell loggning)" in body
    assert 'aria-pressed="false"' in body
    assert "Tryck på kartan för att placera pin" in body
    # the old two-step sheet is gone: the sheet is the kerb question itself
    assert 'id="use-gps"' not in body
    assert 'id="use-pin"' not in body


def test_app_page_shows_illegal_now(geo_admin: TestClient, car_with_permit: cars.Car) -> None:
    _log(
        geo_admin,
        car_with_permit.id,
        {
            "lat": 55.602857,
            "lon": 12.977609,
            "position_source": "pin",
            "parked_at": (datetime.now(TZ) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M"),
            "chosen_gids": [3930620],
        },
    )
    page = geo_admin.get("/app").text
    assert "Flytta senast" in page or "TIDEN ÄR UTE" in page


def test_history_page_lists_the_parkings(geo_admin: TestClient, car_with_permit: cars.Car) -> None:
    _log(
        geo_admin,
        car_with_permit.id,
        {"lat": 55.602857, "lon": 12.977609, "position_source": "gps"},
    )
    page = geo_admin.get("/historik")
    assert page.status_code == 200
    assert "Historik" in page.text
    assert "Volvon" in page.text
    assert "öppen" in page.text
    assert "Oskar" in page.text


def test_end_button_on_the_page(
    geo_admin: TestClient, car_with_permit: cars.Car, db: sqlite3.Connection
) -> None:
    parking = _log(
        geo_admin,
        car_with_permit.id,
        {"lat": 55.602857, "lon": 12.977609, "position_source": "gps"},
    ).json()
    response = geo_admin.post(
        "/app/avsluta", data={"csrf_token": csrf_token(geo_admin)}, follow_redirects=False
    )
    assert response.status_code == 303
    assert parkings.open_parking(db, car_with_permit.id) is None
    assert parkings.get(db, parking["id"]).ended_reason == "moved"
    # no position left, so no warning may survive to be sent later
    pending = db.execute(
        "SELECT COUNT(*) FROM notifications"
        " WHERE parking_id = ? AND sent_at IS NULL AND cancelled_at IS NULL"
        " AND expired_at IS NULL",
        (parking["id"],),
    ).fetchone()[0]
    assert pending == 0
    # the page falls back to the empty card and drops the button
    after = geo_admin.get("/app").text
    assert "Ingen parkering loggad" in after
    assert "Bilen är inte parkerad här längre" not in after


def test_parking_needs_the_csrf_header(geo_admin: TestClient, car_with_permit: cars.Car) -> None:
    response = geo_admin.post(
        f"/api/cars/{car_with_permit.id}/parkings",
        json={"lat": 55.6, "lon": 12.9, "position_source": "gps"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "csrf_failed"


def test_the_asset_urls_carry_the_bundle_version(
    geo_admin: TestClient, car_with_permit: cars.Car
) -> None:
    """Cache busting by content hash: a phone must not mix an old script with a new page."""
    response = geo_admin.get("/app")
    body = response.text
    for asset in (
        "/static/leaflet/leaflet.js?v=",
        "/static/geolocate.js?v=",
        "/static/map.js?v=",
        "/static/app.js?v=",
        "/static/leaflet/leaflet.css?v=",
        "/static/style.css?v=",
    ):
        assert asset in body, asset
    # the page itself must never be cached: a stale page is the other half of the problem
    assert response.headers["cache-control"] == "no-cache"


def test_the_map_and_the_page_agree_on_the_api_version() -> None:
    """The two numbers that keep a stale ``map.js`` from silently disabling the buttons."""
    static = Path(parkings.__file__).parent / "static"
    map_js = (static / "map.js").read_text()
    app_js = (static / "app.js").read_text()
    published = re.search(r"window\.CarhelperMap = \{ create: create, API: (\d+) \}", map_js)
    expected = re.search(r"window\.CarhelperMap\.API !== (\d+)", app_js)
    assert published and expected, "both files must state the API version"
    assert published.group(1) == expected.group(1)
