"""Cars, membership and invitations (§12 phase 4; D18, invariants 20–23).

Two layers, tested separately:

* the data layer (``cars``/``members``/``invites``) — ownership is never orphaned, a revoked
  member can come back, an invite is single use and only its hash is stored;
* the HTTP surface — the §10 matrix (404 for a stranger, 403 for a member who is not the
  owner, 200 for the owner and for an admin) and the page flows that a person actually uses.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from carhelper import cars, invites, members, users
from carhelper.db import connect
from conftest import (
    MEMBER_PASSWORD,
    MEMBER_USERNAME,
    csrf_token,
    login,
)

NOW = datetime(2026, 12, 13, 16, 0, tzinfo=UTC)


def other_user(db: sqlite3.Connection, username: str = "kalle") -> users.User:
    return users.create_user(
        db,
        username=username,
        display_name=username.title(),
        password="kalle-losenord-1",
        now=NOW,
    )


def a_car(db: sqlite3.Connection, owner: users.User, name: str = "Volvon") -> cars.Car:
    return cars.create(db, name=name, owner_id=owner.id, now=NOW, permit_area="GK-Z")


# --- the data layer -----------------------------------------------------------------


def test_create_makes_the_creator_the_owner(db: sqlite3.Connection, admin_user: users.User) -> None:
    car = a_car(db, admin_user)
    assert car.permit_area == "GK-Z"
    assert car.permit_max_days == 7
    assert cars.role_of(db, car.id, admin_user.id) == "owner"
    assert [m.username for m in cars.members(db, car.id)] == [admin_user.username]


def test_a_car_row_and_its_ownership_are_never_half_written(
    db: sqlite3.Connection, admin_user: users.User
) -> None:
    """The insert of the car and of its owner row are one transaction."""
    before = db.execute("SELECT COUNT(*) AS n FROM cars").fetchone()["n"]
    with pytest.raises(sqlite3.IntegrityError):
        # A bad name passes validation only after the car insert would have started, so
        # force the failure inside the transaction by handing a non-existent owner.
        cars.create(db, name="Spöket", owner_id=999_999, now=NOW)
    assert db.execute("SELECT COUNT(*) AS n FROM cars").fetchone()["n"] == before


def test_list_for_user_only_returns_my_cars(db: sqlite3.Connection, admin_user: users.User) -> None:
    mine = a_car(db, admin_user, "Volvon")
    stranger = other_user(db)
    theirs = a_car(db, stranger, "Golfen")

    listed = {summary.car.id for summary in cars.list_for_user(db, admin_user.id)}
    assert listed == {mine.id}
    assert theirs.id not in listed


def test_archived_cars_leave_the_picker_but_stay_readable(
    db: sqlite3.Connection, admin_user: users.User
) -> None:
    car = a_car(db, admin_user)
    cars.archive(db, car.id, now=NOW)
    assert cars.list_for_user(db, admin_user.id) == []
    assert [s.car.id for s in cars.list_for_user(db, admin_user.id, include_archived=True)] == [
        car.id
    ]
    assert cars.role_of(db, car.id, admin_user.id) == "owner"  # membership survives


def test_update_validates_and_normalises(db: sqlite3.Connection, admin_user: users.User) -> None:
    car = a_car(db, admin_user)
    updated = cars.update(
        db, car.id, name="  Golfen ", plate="abc 123", permit_area="gk z", permit_max_days="10"
    )
    assert updated.name == "Golfen"
    assert updated.plate == "ABC 123"
    assert updated.permit_area == "GK-Z"
    assert updated.permit_max_days == 10

    with pytest.raises(cars.InvalidCar):
        cars.update(db, car.id, name="   ")
    with pytest.raises(cars.InvalidCar):
        cars.update(db, car.id, permit_area="Zon 9")
    with pytest.raises(cars.InvalidCar):
        cars.update(db, car.id, permit_max_days="0")


def test_added_member_can_leave_and_come_back(
    db: sqlite3.Connection, admin_user: users.User
) -> None:
    car = a_car(db, admin_user)
    friend = other_user(db)
    members.add(db, car.id, friend.id, added_by=admin_user.id, now=NOW)
    assert cars.role_of(db, car.id, friend.id) == "member"

    members.revoke(db, car.id, friend.id, actor_id=admin_user.id, now=NOW)
    assert cars.role_of(db, car.id, friend.id) is None

    # Re-adding resurrects the same row instead of tripping UNIQUE (car_id, user_id).
    members.add(db, car.id, friend.id, added_by=admin_user.id, now=NOW)
    assert cars.role_of(db, car.id, friend.id) == "member"
    assert db.execute("SELECT COUNT(*) AS n FROM car_members").fetchone()["n"] == 2


def test_the_owner_cannot_be_removed_without_a_successor(
    db: sqlite3.Connection, admin_user: users.User
) -> None:
    car = a_car(db, admin_user)
    with pytest.raises(members.LastOwner):
        members.revoke(db, car.id, admin_user.id, actor_id=admin_user.id, now=NOW)


def test_ownership_transfers_in_one_step(db: sqlite3.Connection, admin_user: users.User) -> None:
    car = a_car(db, admin_user)
    friend = other_user(db)
    members.add(db, car.id, friend.id, added_by=admin_user.id, now=NOW)

    members.transfer_owner(db, car.id, friend.id, actor_id=admin_user.id, now=NOW)

    assert cars.role_of(db, car.id, friend.id) == "owner"
    assert cars.role_of(db, car.id, admin_user.id) == "member"
    assert cars.count_active_owners(db, car.id) == 1


def test_transferring_to_a_stranger_is_refused(
    db: sqlite3.Connection, admin_user: users.User
) -> None:
    car = a_car(db, admin_user)
    stranger = other_user(db)
    with pytest.raises(members.NotAMember):
        members.transfer_owner(db, car.id, stranger.id, actor_id=admin_user.id, now=NOW)


def test_the_database_refuses_a_second_owner(
    db: sqlite3.Connection, admin_user: users.User
) -> None:
    """Invariant 21 is structural: the partial unique index, not a code path."""
    car = a_car(db, admin_user)
    friend = other_user(db)
    members.add(db, car.id, friend.id, added_by=admin_user.id, now=NOW)
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(
            "UPDATE car_members SET role = 'owner' WHERE car_id = ? AND user_id = ?",
            (car.id, friend.id),
        )


# --- invites ------------------------------------------------------------------------


def test_invite_token_is_long_random_and_stored_only_as_a_hash(
    db: sqlite3.Connection, admin_user: users.User
) -> None:
    car = a_car(db, admin_user)
    token, invite = invites.create(db, car.id, created_by=admin_user.id, now=NOW)

    assert len(token) >= 40
    assert invite.expires_at == (NOW + timedelta(days=14)).isoformat(timespec="seconds")
    stored = [row["token_hash"] for row in db.execute("SELECT token_hash FROM car_invites")]
    assert stored == [invites.hash_token(token)]
    assert token not in stored


def test_accepting_an_invite_adds_the_member_once(
    db: sqlite3.Connection, admin_user: users.User
) -> None:
    car = a_car(db, admin_user)
    friend = other_user(db)
    token, _invite = invites.create(db, car.id, created_by=admin_user.id, now=NOW)

    outcome, accepted = invites.accept(db, token, user_id=friend.id, now=NOW)
    assert outcome is invites.AcceptOutcome.OK
    assert accepted is not None and accepted.car_id == car.id
    assert cars.role_of(db, car.id, friend.id) == "member"

    # A refresh is not an error, and does not add a second row.
    again, _ = invites.accept(db, token, user_id=friend.id, now=NOW)
    assert again is invites.AcceptOutcome.OK
    assert db.execute("SELECT COUNT(*) AS n FROM car_members").fetchone()["n"] == 2


def test_a_used_invite_is_gone_for_anybody_else(
    db: sqlite3.Connection, admin_user: users.User
) -> None:
    car = a_car(db, admin_user)
    first, second = other_user(db, "kalle"), other_user(db, "lisa")
    token, _ = invites.create(db, car.id, created_by=admin_user.id, now=NOW)

    invites.accept(db, token, user_id=first.id, now=NOW)
    outcome, _ = invites.accept(db, token, user_id=second.id, now=NOW)
    assert outcome is invites.AcceptOutcome.GONE
    assert cars.role_of(db, car.id, second.id) is None


def test_an_expired_invite_is_gone(db: sqlite3.Connection, admin_user: users.User) -> None:
    car = a_car(db, admin_user)
    friend = other_user(db)
    token, _ = invites.create(db, car.id, created_by=admin_user.id, now=NOW)

    outcome, _ = invites.accept(db, token, user_id=friend.id, now=NOW + timedelta(days=15))
    assert outcome is invites.AcceptOutcome.GONE


def test_a_revoked_invite_is_gone(db: sqlite3.Connection, admin_user: users.User) -> None:
    car = a_car(db, admin_user)
    friend = other_user(db)
    token, invite = invites.create(db, car.id, created_by=admin_user.id, now=NOW)
    invites.revoke(db, invite.id, now=NOW)

    outcome, _ = invites.accept(db, token, user_id=friend.id, now=NOW)
    assert outcome is invites.AcceptOutcome.GONE


def test_an_existing_member_gets_already_member(
    db: sqlite3.Connection, admin_user: users.User
) -> None:
    car = a_car(db, admin_user)
    token, _ = invites.create(db, car.id, created_by=admin_user.id, now=NOW)
    outcome, _ = invites.accept(db, token, user_id=admin_user.id, now=NOW)
    assert outcome is invites.AcceptOutcome.ALREADY_MEMBER


def test_an_owner_invite_transfers_ownership(
    db: sqlite3.Connection, admin_user: users.User
) -> None:
    car = a_car(db, admin_user)
    friend = other_user(db)
    token, _ = invites.create(db, car.id, created_by=admin_user.id, now=NOW, role=cars.ROLE_OWNER)
    outcome, _ = invites.accept(db, token, user_id=friend.id, now=NOW)

    assert outcome is invites.AcceptOutcome.OK
    assert cars.role_of(db, car.id, friend.id) == "owner"
    assert cars.count_active_owners(db, car.id) == 1


def test_an_unknown_token_is_gone(db: sqlite3.Connection) -> None:
    """A made-up token cannot promote anybody, and does not raise."""
    outcome, invite = invites.accept(db, "påhittad-token", user_id=1, now=NOW)
    assert outcome is invites.AcceptOutcome.GONE
    assert invite is None


# --- the JSON API (§10) -------------------------------------------------------------


def test_api_lists_only_my_cars(as_admin: TestClient, member_user: users.User) -> None:
    created = as_admin.post(
        "/api/cars",
        json={"name": "Volvon", "plate": "abc 123", "permit_area": "GK-Z"},
        headers={"X-CSRF-Token": csrf_token(as_admin)},
    )
    assert created.status_code == 201
    body = created.json()
    assert body["name"] == "Volvon"
    assert body["plate"] == "ABC 123"
    assert body["role"] == "owner"
    assert body["archived"] is False

    mine = as_admin.get("/api/cars").json()
    assert [car["name"] for car in mine] == ["Volvon"]

    # A different user sees nothing (they belong to no car yet).
    other = TestClient(as_admin.app)
    login(other, MEMBER_USERNAME, MEMBER_PASSWORD)
    assert other.get("/api/cars").json() == []


def test_state_is_404_for_a_stranger_and_200_for_a_member(
    as_admin: TestClient, as_member: TestClient
) -> None:
    """Invariant 20: a non-member cannot tell an existing car from a missing one."""
    car_id = as_admin.post(
        "/api/cars",
        json={"name": "Volvon"},
        headers={"X-CSRF-Token": csrf_token(as_admin)},
    ).json()["id"]

    assert as_member.get(f"/api/cars/{car_id}/state").status_code == 404
    assert as_member.get("/api/cars/99999/state").status_code == 404

    state = as_admin.get(f"/api/cars/{car_id}/state")
    assert state.status_code == 200
    body = state.json()
    assert body["car"]["name"] == "Volvon"
    assert body["role"] == "owner"
    assert body["open_parking"] is None
    assert body["deadline"] is None  # phase 5 fills this in
    assert body["server_time"]


def test_a_member_cannot_edit_the_car_but_the_owner_can(
    as_admin: TestClient, as_member: TestClient, member_user: users.User
) -> None:
    created = as_admin.post(
        "/api/cars",
        json={"name": "Volvon"},
        headers={"X-CSRF-Token": csrf_token(as_admin)},
    ).json()

    # Invite the member through the API, then let them accept.
    invite = as_admin.post(
        f"/api/cars/{created['id']}/invites",
        json={},
        headers={"X-CSRF-Token": csrf_token(as_admin)},
    )
    assert invite.status_code == 201
    token = invite.json()["token"]
    assert invite.headers["cache-control"] == "no-store"

    accepted = as_member.post(
        f"/api/invites/{token}/accept",
        json={},
        headers={"X-CSRF-Token": csrf_token(as_member)},
    )
    assert accepted.status_code == 200
    assert accepted.json()["car"]["role"] == "member"
    assert as_member.get(f"/api/cars/{created['id']}/state").status_code == 200

    forbidden = as_member.patch(
        f"/api/cars/{created['id']}",
        json={"name": "Kapad"},
        headers={"X-CSRF-Token": csrf_token(as_member)},
    )
    assert forbidden.status_code == 403
    assert forbidden.json()["error"]["code"] == "403"

    renamed = as_admin.patch(
        f"/api/cars/{created['id']}",
        json={"name": "Volvon 2"},
        headers={"X-CSRF-Token": csrf_token(as_admin)},
    )
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Volvon 2"


def test_a_used_invite_is_gone_for_a_third_person(
    as_admin: TestClient, as_member: TestClient, member_user: users.User
) -> None:
    car_id = as_admin.post(
        "/api/cars", json={"name": "Volvon"}, headers={"X-CSRF-Token": csrf_token(as_admin)}
    ).json()["id"]
    token = as_admin.post(
        f"/api/cars/{car_id}/invites", json={}, headers={"X-CSRF-Token": csrf_token(as_admin)}
    ).json()["token"]

    assert (
        as_member.post(
            f"/api/invites/{token}/accept",
            json={},
            headers={"X-CSRF-Token": csrf_token(as_member)},
        ).status_code
        == 200
    )
    # The same person clicking again is idempotent, not an error.
    assert (
        as_member.post(
            f"/api/invites/{token}/accept",
            json={},
            headers={"X-CSRF-Token": csrf_token(as_member)},
        ).status_code
        == 200
    )

    # A third person needs an account; the invite must be gone for them (410).
    created = as_admin.post(
        "/api/admin/users",
        json={"username": "kalle", "display_name": "Kalle"},
        headers={"X-CSRF-Token": csrf_token(as_admin)},
    ).json()
    third = TestClient(as_admin.app)
    login(third, "kalle", created["one_time_password"])
    third.post(
        "/byt-losenord",
        data={
            "csrf_token": csrf_token(third),
            "current": created["one_time_password"],
            "new": "kalles-egna-losenord-1",
            "repeat": "kalles-egna-losenord-1",
        },
        follow_redirects=False,
    )

    stranger = third.post(
        f"/api/invites/{token}/accept", json={}, headers={"X-CSRF-Token": csrf_token(third)}
    )
    assert stranger.status_code == 410
    assert stranger.json()["error"]["code"] == "invite_gone"


def test_a_forced_password_change_blocks_the_api_until_it_is_done(as_admin: TestClient) -> None:
    created = as_admin.post(
        "/api/admin/users",
        json={"username": "kalle", "display_name": "Kalle"},
        headers={"X-CSRF-Token": csrf_token(as_admin)},
    ).json()
    new_client = TestClient(as_admin.app)
    login(new_client, "kalle", created["one_time_password"])

    blocked = new_client.get("/api/cars")
    assert blocked.status_code == 403
    assert blocked.json()["error"]["code"] == "password_change_required"


def test_removing_the_only_owner_is_409(
    as_admin: TestClient, db: sqlite3.Connection, admin_user: users.User
) -> None:
    car_id = as_admin.post(
        "/api/cars", json={"name": "Volvon"}, headers={"X-CSRF-Token": csrf_token(as_admin)}
    ).json()["id"]
    response = as_admin.delete(
        f"/api/cars/{car_id}/members/{admin_user.id}",
        headers={"X-CSRF-Token": csrf_token(as_admin)},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "last_owner"
    assert cars.role_of(db, car_id, admin_user.id) == "owner"


def test_ownership_can_be_handed_over_via_the_api(
    as_admin: TestClient, member_user: users.User, admin_user: users.User, db: sqlite3.Connection
) -> None:
    car_id = as_admin.post(
        "/api/cars", json={"name": "Volvon"}, headers={"X-CSRF-Token": csrf_token(as_admin)}
    ).json()["id"]
    members.add(db, car_id, member_user.id, added_by=admin_user.id, now=NOW)

    response = as_admin.post(
        f"/api/cars/{car_id}/owner",
        json={"user_id": member_user.id},
        headers={"X-CSRF-Token": csrf_token(as_admin)},
    )
    assert response.status_code == 200
    assert cars.role_of(db, car_id, member_user.id) == "owner"
    assert cars.role_of(db, car_id, admin_user.id) == "member"


def test_an_archived_car_leaves_the_list_but_stays_readable(
    as_admin: TestClient, member_user: users.User, admin_user: users.User, db: sqlite3.Connection
) -> None:
    car_id = as_admin.post(
        "/api/cars", json={"name": "Volvon"}, headers={"X-CSRF-Token": csrf_token(as_admin)}
    ).json()["id"]
    members.add(db, car_id, member_user.id, added_by=admin_user.id, now=NOW)

    archived = as_admin.post(
        f"/api/cars/{car_id}/archive", json={}, headers={"X-CSRF-Token": csrf_token(as_admin)}
    )
    assert archived.status_code == 204
    assert as_admin.get("/api/cars").json() == []
    # Invariant 20 only asks for membership; the archive hides it from the picker, not from
    # the people it belongs to.
    assert as_admin.get(f"/api/cars/{car_id}/state").status_code == 200


def test_the_plaintext_invite_token_never_reaches_the_database_file(
    as_admin: TestClient, settings
) -> None:
    car_id = as_admin.post(
        "/api/cars", json={"name": "Volvon"}, headers={"X-CSRF-Token": csrf_token(as_admin)}
    ).json()["id"]
    token = as_admin.post(
        f"/api/cars/{car_id}/invites", json={}, headers={"X-CSRF-Token": csrf_token(as_admin)}
    ).json()["token"]

    database = Path(settings.database_path)
    blobs = [database.read_bytes()]
    for suffix in ("-wal", "-shm"):
        sidecar = database.with_name(database.name + suffix)
        if sidecar.exists():
            blobs.append(sidecar.read_bytes())
    assert token.encode() not in b"".join(blobs)
    # …while the hash is there, so the invite still works.
    conn = connect(settings)
    try:
        assert invites.find(conn, token) is not None
    finally:
        conn.close()


# --- the pages ----------------------------------------------------------------------


def test_garage_page_has_an_empty_state(as_member: TestClient) -> None:
    response = as_member.get("/bilar")
    assert response.status_code == 200
    assert "Inga bilar än" in response.text
    assert "Skapa bil" in response.text

    app_page = as_member.get("/app")
    assert "Du har" in app_page.text
    assert "ingen bil" in app_page.text


def test_creating_a_car_from_the_page(as_member: TestClient) -> None:
    response = as_member.post(
        "/bilar",
        data={
            "csrf_token": csrf_token(as_member),
            "name": "Golfen",
            "plate": "xyz 987",
            "permit_area": "gk z",
            "permit_max_days": "7",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/bilar/")

    page = as_member.get(location)
    assert page.status_code == 200
    assert "Golfen" in page.text
    assert "XYZ 987" in page.text
    assert "GK-Z" in page.text


def test_page_creation_rejects_a_blank_name(as_member: TestClient) -> None:
    response = as_member.post(
        "/bilar",
        data={"csrf_token": csrf_token(as_member), "name": "   "},
    )
    assert response.status_code == 400
    assert "namn" in response.text.lower()


def test_a_form_post_without_csrf_is_refused(as_member: TestClient) -> None:
    response = as_member.post("/bilar", data={"name": "Golfen"})
    assert response.status_code == 403
    assert "Ladda om" in response.text


def test_the_owner_edits_the_car_from_the_page(
    as_admin: TestClient, admin_user: users.User, db: sqlite3.Connection
) -> None:
    car_id = as_admin.post(
        "/api/cars", json={"name": "Volvon"}, headers={"X-CSRF-Token": csrf_token(as_admin)}
    ).json()["id"]

    response = as_admin.post(
        f"/bilar/{car_id}",
        data={
            "csrf_token": csrf_token(as_admin),
            "name": "Volvon 2",
            "plate": "def 456",
            "permit_area": "Boende-13",
            "permit_max_days": "5",
        },
    )
    assert response.status_code == 200
    assert "Sparat." in response.text
    assert "Volvon 2" in response.text

    car = cars.get(db, car_id)
    assert car is not None
    assert (car.plate, car.permit_area, car.permit_max_days) == ("DEF 456", "Boende-13", 5)


def test_the_page_shows_the_validation_error(as_admin: TestClient, admin_user: users.User) -> None:
    car_id = as_admin.post(
        "/api/cars", json={"name": "Volvon"}, headers={"X-CSRF-Token": csrf_token(as_admin)}
    ).json()["id"]
    response = as_admin.post(
        f"/bilar/{car_id}",
        data={
            "csrf_token": csrf_token(as_admin),
            "name": "  ",
            "permit_area": "",
            "permit_max_days": "7",
        },
    )
    assert response.status_code == 400
    assert "namn" in response.text.lower()


def test_the_owner_manages_members_from_the_page(
    as_admin: TestClient, member_user: users.User, admin_user: users.User, db: sqlite3.Connection
) -> None:
    car_id = as_admin.post(
        "/api/cars", json={"name": "Volvon"}, headers={"X-CSRF-Token": csrf_token(as_admin)}
    ).json()["id"]
    members.add(db, car_id, member_user.id, added_by=admin_user.id, now=NOW)

    promoted = as_admin.post(
        f"/bilar/{car_id}/agare",
        data={"csrf_token": csrf_token(as_admin), "user_id": str(member_user.id)},
    )
    assert promoted.status_code == 200
    assert "Ägaren är bytt." in promoted.text
    assert cars.role_of(db, car_id, member_user.id) == "owner"

    # Handing it back and then removing works the same way, and the removed member is gone.
    as_admin.post(
        f"/bilar/{car_id}/agare",
        data={"csrf_token": csrf_token(as_admin), "user_id": str(admin_user.id)},
    )
    removed = as_admin.post(
        f"/bilar/{car_id}/medlemmar/{member_user.id}/ta-bort",
        data={"csrf_token": csrf_token(as_admin)},
    )
    assert removed.status_code == 200
    assert "borttagen" in removed.text
    assert cars.role_of(db, car_id, member_user.id) is None


def test_removing_the_only_owner_from_the_page_explains_why(
    as_admin: TestClient, admin_user: users.User
) -> None:
    car_id = as_admin.post(
        "/api/cars", json={"name": "Volvon"}, headers={"X-CSRF-Token": csrf_token(as_admin)}
    ).json()["id"]
    response = as_admin.post(
        f"/bilar/{car_id}/medlemmar/{admin_user.id}/ta-bort",
        data={"csrf_token": csrf_token(as_admin)},
    )
    assert response.status_code == 409
    assert "ägare" in response.text.lower()


def test_an_archived_car_leaves_the_picker_from_the_page(
    as_admin: TestClient, admin_user: users.User, db: sqlite3.Connection
) -> None:
    car_id = as_admin.post(
        "/api/cars", json={"name": "Volvon"}, headers={"X-CSRF-Token": csrf_token(as_admin)}
    ).json()["id"]
    response = as_admin.post(
        f"/bilar/{car_id}/arkivera",
        data={"csrf_token": csrf_token(as_admin)},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/bilar"

    # Gone from the API list and from the app's selection …
    assert [s.car.id for s in cars.list_for_user(db, admin_user.id)] == []
    assert as_admin.get("/api/cars").json() == []
    assert "ingen bil" in as_admin.get("/app").text

    # … but still listed on /bilar, marked as archived, so its history stays reachable.
    page = as_admin.get("/bilar")
    assert "Volvon" in page.text
    assert "arkiverad" in page.text


def test_a_member_can_leave_from_the_page(
    as_admin: TestClient,
    as_member: TestClient,
    member_user: users.User,
    admin_user: users.User,
    db: sqlite3.Connection,
) -> None:
    car_id = as_admin.post(
        "/api/cars", json={"name": "Volvon"}, headers={"X-CSRF-Token": csrf_token(as_admin)}
    ).json()["id"]
    members.add(db, car_id, member_user.id, added_by=admin_user.id, now=NOW)

    response = as_member.post(
        f"/bilar/{car_id}/lamna",
        data={"csrf_token": csrf_token(as_member)},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert cars.role_of(db, car_id, member_user.id) is None
    assert as_member.get(f"/bilar/{car_id}").status_code == 404


def test_the_owner_cannot_leave(as_admin: TestClient) -> None:
    car_id = as_admin.post(
        "/api/cars", json={"name": "Volvon"}, headers={"X-CSRF-Token": csrf_token(as_admin)}
    ).json()["id"]
    response = as_admin.post(f"/bilar/{car_id}/lamna", data={"csrf_token": csrf_token(as_admin)})
    assert response.status_code == 409
    assert "ägare" in response.text.lower()


def test_api_rejects_bad_car_input(as_admin: TestClient) -> None:
    blank = as_admin.post(
        "/api/cars", json={"name": " "}, headers={"X-CSRF-Token": csrf_token(as_admin)}
    )
    assert blank.status_code == 400
    assert blank.json()["error"]["code"] == "invalid_car"

    car_id = as_admin.post(
        "/api/cars", json={"name": "Volvon"}, headers={"X-CSRF-Token": csrf_token(as_admin)}
    ).json()["id"]
    bad_role = as_admin.post(
        f"/api/cars/{car_id}/invites",
        json={"role": "chef"},
        headers={"X-CSRF-Token": csrf_token(as_admin)},
    )
    assert bad_role.status_code == 400
    assert bad_role.json()["error"]["code"] == "invalid_role"


def test_the_owner_sees_settings_the_member_sees_read_only(
    as_admin: TestClient,
    as_member: TestClient,
    member_user: users.User,
    admin_user: users.User,
    db: sqlite3.Connection,
) -> None:
    car_id = as_admin.post(
        "/api/cars", json={"name": "Volvon"}, headers={"X-CSRF-Token": csrf_token(as_admin)}
    ).json()["id"]
    members.add(db, car_id, member_user.id, added_by=admin_user.id, now=NOW)

    owner_view = as_admin.get(f"/bilar/{car_id}")
    assert owner_view.status_code == 200
    assert "Bjud in någon" in owner_view.text
    assert "Arkivera bilen" in owner_view.text

    member_view = as_member.get(f"/bilar/{car_id}")
    assert member_view.status_code == 200
    assert "Bjud in någon" not in member_view.text
    assert "Lämna" in member_view.text


def test_a_stranger_gets_404_on_the_car_page(as_admin: TestClient, as_member: TestClient) -> None:
    car_id = as_admin.post(
        "/api/cars", json={"name": "Volvon"}, headers={"X-CSRF-Token": csrf_token(as_admin)}
    ).json()["id"]
    assert as_member.get(f"/bilar/{car_id}").status_code == 404


def test_invite_page_and_accept_flow(
    as_admin: TestClient, as_member: TestClient, member_user: users.User
) -> None:
    car_id = as_admin.post(
        "/api/cars", json={"name": "Volvon"}, headers={"X-CSRF-Token": csrf_token(as_admin)}
    ).json()["id"]
    token = as_admin.post(
        f"/api/cars/{car_id}/invites", json={}, headers={"X-CSRF-Token": csrf_token(as_admin)}
    ).json()["token"]

    page = as_member.get(f"/inbjudan/{token}")
    assert page.status_code == 200
    assert "Volvon" in page.text
    assert "Gå med" in page.text

    accepted = as_member.post(
        f"/inbjudan/{token}", data={"csrf_token": csrf_token(as_member)}, follow_redirects=False
    )
    assert accepted.status_code == 303
    assert accepted.headers["location"] == "/app"
    assert as_member.get(f"/api/cars/{car_id}/state").status_code == 200

    # Opening the same link again says "already a member" and is not an error.
    again = as_member.get(f"/inbjudan/{token}")
    assert again.status_code == 200
    assert "Redan med" in again.text


def test_an_unknown_invite_link_is_410(as_member: TestClient) -> None:
    response = as_member.get("/inbjudan/pahittad-token")
    assert response.status_code == 410
    assert "Ogiltig" in response.text
