"""Public share links: creation, expiry, revocation and the unauthenticated map."""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from carhelper import cars, members, parkings, shares
from carhelper.config import Settings
from conftest import MEMBER_PASSWORD, MEMBER_USERNAME, csrf_token

NOW = datetime(2026, 12, 12, 16, 30, tzinfo=UTC)
LINK_RE = re.compile(r"https?://[^\"\s<>]+/share/([A-Za-z0-9_-]+)")


@pytest.fixture
def car(db: sqlite3.Connection, admin_user) -> cars.Car:
    return cars.create(
        db,
        name="Volvon",
        owner_id=admin_user.id,
        now=NOW,
        permit_area="GK-Z",
        permit_max_days=7,
    )


@pytest.fixture
def admin_client(loaded: Settings, admin_user):
    from carhelper.app import create_app
    from conftest import login

    with TestClient(create_app(loaded)) as client:
        assert login(client).status_code == 303
        yield client


def _log(loaded: Settings, db: sqlite3.Connection, car: cars.Car, user_id: int) -> None:
    parkings.log_parking(
        db,
        car=car,
        user_id=user_id,
        lat=55.6017,
        lon=12.9766,
        position_source="gps",
        parked_at=NOW,
        logged_at=NOW,
        settings=loaded,
        chosen_gids=(3929613,),
    )


def _create_link(client: TestClient, car_id: int, days: str = "") -> tuple[str, str]:
    response = client.post(
        f"/bilar/{car_id}/dela",
        data={"csrf_token": csrf_token(client), "days": days},
    )
    assert response.status_code == 200, response.text
    match = LINK_RE.search(response.text)
    assert match, response.text
    return match.group(1), response.text


def test_share_link_opens_the_public_map(loaded: Settings, admin_client, car, db, admin_user):
    _log(loaded, db, car, admin_user.id)

    token, body = _create_link(admin_client, car.id, days="7")
    assert "Delningslänk" in body
    row = db.execute("SELECT * FROM car_shares WHERE car_id = ?", (car.id,)).fetchone()
    assert row is not None
    assert row["token_hash"] != token
    assert row["token_hash"] == shares.hash_token(token)
    assert row["expires_at"] is not None

    public = TestClient(admin_client.app)
    page = public.get(f"/share/{token}")
    assert page.status_code == 200
    html = page.text
    assert "Här är bilen!" in html
    assert 'id="map"' in html
    assert f"/api/share/{token}/rules/geojson" in html
    assert "open-in-maps" in html
    assert "55.6017" in html
    # no car name and no account controls leak onto the public page
    assert "Volvon" not in html
    assert "Logga ut" not in html

    # public geodata layer works without a session and returns the fixture rules
    geo = public.get(
        f"/api/share/{token}/rules/geojson",
        params={"bbox": "12.97,55.60,12.98,55.61", "layer": "miljo"},
    )
    assert geo.status_code == 200
    payload = geo.json()
    assert payload["type"] == "FeatureCollection"
    assert payload["features"]
    assert {"text", "day", "colour"} <= set(payload["features"][0]["properties"])

    permit = public.get(
        f"/api/share/{token}/rules/geojson",
        params={"bbox": "12.97,55.60,12.98,55.61", "layer": "permit"},
    )
    assert permit.status_code == 200
    assert permit.json()["type"] == "FeatureCollection"

    # a share link does not open any authenticated surface
    assert public.get("/app", follow_redirects=False).status_code == 302
    state = public.get(f"/api/cars/{car.id}/state")
    assert state.status_code == 401


def test_unlimited_share_has_no_expiry(loaded: Settings, admin_client, car, db):
    token, body = _create_link(admin_client, car.id, days="")
    assert "Tills vidare" in body
    row = db.execute("SELECT expires_at FROM car_shares WHERE car_id = ?", (car.id,)).fetchone()
    assert row["expires_at"] is None
    public = TestClient(admin_client.app)
    assert public.get(f"/share/{token}").status_code == 200


def test_expired_share_is_gone(loaded: Settings, admin_client, car, db):
    token, _ = shares.create(
        conn=db, car_id=car.id, created_by=1, now=NOW, expires_at=NOW - timedelta(minutes=1)
    )
    public = TestClient(admin_client.app)
    assert public.get(f"/share/{token}").status_code == 404
    geo = public.get(
        f"/api/share/{token}/rules/geojson",
        params={"bbox": "12.97,55.60,12.98,55.61"},
    )
    assert geo.status_code == 404
    assert geo.json()["error"]["code"] == "not_found"


def test_revoked_share_is_gone(loaded: Settings, admin_client, car, db):
    token, _ = _create_link(admin_client, car.id, days="30")
    share_id = db.execute("SELECT id FROM car_shares WHERE car_id = ?", (car.id,)).fetchone()["id"]
    response = admin_client.post(
        f"/bilar/{car.id}/dela/{share_id}/ta-bort",
        data={"csrf_token": csrf_token(admin_client)},
    )
    assert response.status_code == 200
    assert db.execute("SELECT revoked_at FROM car_shares WHERE id = ?", (share_id,)).fetchone()[
        "revoked_at"
    ]
    public = TestClient(admin_client.app)
    assert public.get(f"/share/{token}").status_code == 404


def test_invalid_days_is_rejected(loaded: Settings, admin_client, car, db):
    response = admin_client.post(
        f"/bilar/{car.id}/dela",
        data={"csrf_token": csrf_token(admin_client), "days": "0"},
    )
    assert response.status_code == 400
    assert "Giltighetstiden" in response.text
    assert (
        db.execute("SELECT COUNT(*) FROM car_shares WHERE car_id = ?", (car.id,)).fetchone()[0] == 0
    )


def test_strangers_cannot_create_shares_but_members_can(
    loaded: Settings, admin_client, car, db, admin_user, member_user
):
    # Anna is not a member of this car: creating a link is a 404, not a 403.
    stranger = TestClient(admin_client.app)
    from conftest import login

    assert login(stranger, MEMBER_USERNAME, MEMBER_PASSWORD).status_code == 303
    stranger.get("/bilar")
    response = stranger.post(
        f"/bilar/{car.id}/dela",
        data={"csrf_token": csrf_token(stranger), "days": "1"},
    )
    assert response.status_code == 404

    members.add(db, car.id, member_user.id, added_by=admin_user.id, now=NOW)
    response = stranger.post(
        f"/bilar/{car.id}/dela",
        data={"csrf_token": csrf_token(stranger), "days": "1"},
    )
    assert response.status_code == 200
    assert LINK_RE.search(response.text)


def test_share_page_without_open_parking_says_so(loaded: Settings, admin_client, car):
    token, _ = _create_link(admin_client, car.id, days="1")
    public = TestClient(admin_client.app)
    page = public.get(f"/share/{token}")
    assert page.status_code == 200
    assert "Här är bilen!" in page.text
    assert "Bilen är inte parkerad just nu." in page.text
    assert 'id="open-in-maps"' not in page.text


def test_unknown_token_is_404(loaded: Settings, admin_client):
    public = TestClient(admin_client.app)
    assert public.get("/share/finnsinte123").status_code == 404
    assert (
        public.get(
            "/api/share/finnsinte123/rules/geojson",
            params={"bbox": "12.97,55.60,12.98,55.61"},
        ).status_code
        == 404
    )
