"""Phase 3: passwords, sessions, CSRF, the login flow and the guards (§12 phase 3).

The acceptance in the plan is checked here by running it: a `create-admin`-style account
logging in through the real form gets a ``Secure; HttpOnly; SameSite=Lax`` cookie, `/app`
without one is a 302, five bad logins make the sixth a 429, and an admin-created user is
forced through ``/byt-losenord`` before anything else.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from carhelper import security, users, web
from carhelper.app import create_app
from carhelper.db import connect, init_db
from carhelper.security import (
    CSRF_COOKIE,
    SESSION_COOKIE,
    create_session,
    csrf_matches,
    generate_one_time_password,
    hash_password,
    hash_token,
    load_session,
    revoke_session,
    verify_password,
)
from conftest import (
    ADMIN_PASSWORD,
    ADMIN_USERNAME,
    build_settings,
    csrf_token,
    login,
)

NOW = datetime(2026, 12, 13, 16, 0, tzinfo=UTC)


# --- password hashing ---------------------------------------------------------------


def test_documented_scrypt_cost_produces_a_verifiable_hash() -> None:
    """The suite runs with a cheap n; this one pays for the real thing (§3 D9)."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(security, "SCRYPT_N", 2**15)
        stored = hash_password("ett-riktigt-losenord")
        assert stored.startswith("scrypt$32768$8$1$")
        assert verify_password("ett-riktigt-losenord", stored) is True
        assert verify_password("fel-losenord", stored) is False


def test_hash_round_trip_and_rejection() -> None:
    stored = hash_password("korrekt-häst-batteri")
    assert verify_password("korrekt-häst-batteri", stored) is True
    assert verify_password("Korrekt-häst-batteri", stored) is False
    assert verify_password("", stored) is False
    assert verify_password("korrekt-häst-batteri", None) is False


def test_two_hashes_of_the_same_password_differ() -> None:
    assert hash_password("samma-losenord") != hash_password("samma-losenord")


@pytest.mark.parametrize(
    "stored",
    [
        "",
        "plaintext",
        "scrypt$32768$8$1$notbase64$alsonot",
        "md5$1$1$1$aaaa$bbbb",
        "scrypt$1$8$1$YWJj$ZGVm",  # n below the sanity floor
        "scrypt$32768$8$1$YWJj",  # missing a field
    ],
)
def test_malformed_hashes_never_raise(stored: str) -> None:
    assert verify_password("vad-som-helst", stored) is False


def test_empty_password_cannot_be_hashed() -> None:
    with pytest.raises(security.PasswordError):
        hash_password("")


def test_password_policy_is_expressed_in_swedish() -> None:
    assert security.password_problem("") is not None
    assert "minst 10 tecken" in (security.password_problem("kort") or "")
    assert "blanksteg" in (security.password_problem(" ledande-blanksteg") or "")
    assert security.password_problem("tillräckligt-långt") is None


def test_one_time_passwords_are_grouped_and_have_no_look_alikes() -> None:
    password = generate_one_time_password()
    assert re.fullmatch(r"[a-z2-9]{4}(-[a-z2-9]{4}){3}", password)
    assert not set("ilo01") & set(password.replace("-", ""))
    assert len({generate_one_time_password() for _ in range(50)}) == 50


# --- sessions -----------------------------------------------------------------------


def _user(db: sqlite3.Connection, username: str = "testperson") -> users.User:
    return users.create_user(
        db, username=username, display_name="Test Person", password="test-losenord-1", now=NOW
    )


def test_session_token_never_reaches_the_database(db: sqlite3.Connection) -> None:
    user = _user(db)
    session = create_session(db, user.id, now=NOW, ttl_days=14)
    stored = [row["token_hash"] for row in db.execute("SELECT token_hash FROM sessions")]
    assert stored == [hash_token(session.token)]
    assert session.token not in stored
    assert session.token not in db.execute("SELECT token_hash FROM sessions").fetchone()[0]


def test_session_loads_the_user(db: sqlite3.Connection) -> None:
    user = _user(db)
    session = create_session(db, user.id, now=NOW, ttl_days=14)
    row = load_session(db, session.token, now=NOW + timedelta(days=1))
    assert row is not None
    assert row["id"] == user.id
    assert row["username"] == user.username


def test_expired_session_is_refused_and_deleted(db: sqlite3.Connection) -> None:
    user = _user(db)
    session = create_session(db, user.id, now=NOW, ttl_days=1)
    assert load_session(db, session.token, now=NOW + timedelta(days=2)) is None
    assert db.execute("SELECT COUNT(*) AS n FROM sessions").fetchone()["n"] == 0


def test_unknown_token_is_refused(db: sqlite3.Connection) -> None:
    _user(db)
    assert load_session(db, "not-a-real-token", now=NOW) is None


def test_a_disabled_user_loses_their_session(db: sqlite3.Connection) -> None:
    user = _user(db)
    session = create_session(db, user.id, now=NOW, ttl_days=14)
    users.set_disabled(db, user.id, True, now=NOW)
    assert load_session(db, session.token, now=NOW) is None
    assert db.execute("SELECT COUNT(*) AS n FROM sessions").fetchone()["n"] == 0


def test_revoke_session_removes_the_row(db: sqlite3.Connection) -> None:
    user = _user(db)
    session = create_session(db, user.id, now=NOW, ttl_days=14)
    revoke_session(db, session.token)
    assert load_session(db, session.token, now=NOW) is None
    revoke_session(db, None)  # a request without a cookie must not explode


def test_csrf_comparison() -> None:
    assert csrf_matches("abc", "abc") is True
    assert csrf_matches("abc", "abd") is False
    assert csrf_matches("", "") is False
    assert csrf_matches(None, "abc") is False


# --- the login page and the login form ----------------------------------------------


def test_login_through_the_form_sets_the_documented_cookie(tmp_path: Path) -> None:
    """The acceptance line: ``Secure; HttpOnly; SameSite=Lax`` on the session cookie.

    The client speaks https so the browser rules for a Secure cookie apply here too — over
    plain http, httpx (rightly) refuses to send one back.
    """
    settings = build_settings(tmp_path, COOKIE_SECURE="true")
    init_db(settings)
    conn = connect(settings)
    try:
        users.create_user(
            conn,
            username=ADMIN_USERNAME,
            display_name="Oskar",
            password=ADMIN_PASSWORD,
            now=datetime.now(UTC),
            is_admin=True,
        )
    finally:
        conn.close()

    with TestClient(create_app(settings), base_url="https://testserver") as client:
        page = client.get("/login")
        assert "Secure" in page.headers["set-cookie"]  # the CSRF cookie first
        token = page.cookies[CSRF_COOKIE]
        response = client.post(
            "/login",
            data={
                "csrf_token": token,
                "username": ADMIN_USERNAME,
                "password": ADMIN_PASSWORD,
            },
            follow_redirects=False,
        )
        assert client.get("/app").status_code == 200

    assert response.status_code == 303
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{SESSION_COOKIE}=")
    assert "Secure" in cookie
    assert "HttpOnly" in cookie
    assert "SameSite=lax" in cookie
    assert "Max-Age=1209600" in cookie  # SESSION_TTL_DAYS=14


def test_wrong_password_is_vague(client: TestClient, admin_user: users.User) -> None:
    response = login(client, ADMIN_USERNAME, "fel-losenord-här")
    assert response.status_code == 401
    assert "Fel användarnamn eller lösenord" in response.text
    assert "finns inte" not in response.text.lower()


def test_unknown_user_gives_the_same_answer(client: TestClient, admin_user: users.User) -> None:
    response = login(client, "finnsinte", "vad-som-helst-1")
    assert response.status_code == 401
    assert "Fel användarnamn eller lösenord" in response.text


def test_sixth_bad_login_is_locked_out(client: TestClient, admin_user: users.User) -> None:
    for _ in range(5):
        assert login(client, ADMIN_USERNAME, "fel-igen-123").status_code == 401
    response = login(client, ADMIN_USERNAME, "fel-igen-123")
    assert response.status_code == 429
    assert "För många försök" in response.text

    # Even the right password is refused while the lockout stands.
    assert login(client, ADMIN_USERNAME, ADMIN_PASSWORD).status_code == 429


def test_login_without_csrf_is_refused(client: TestClient, admin_user: users.User) -> None:
    client.get("/login")
    response = client.post(
        "/login",
        data={"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD},
        follow_redirects=False,
    )
    assert response.status_code == 403
    assert "Ladda om" in response.text


def test_rotating_the_username_does_not_reset_the_lockout(
    client: TestClient, admin_user: users.User
) -> None:
    for index in range(5):
        login(client, f"påhittad{index}", "fel-losenord-123")
    assert login(client, ADMIN_USERNAME, ADMIN_PASSWORD).status_code == 429


def test_successful_login_goes_to_app(client: TestClient, admin_user: users.User) -> None:
    response = login(client)
    assert response.status_code == 303
    assert response.headers["location"] == "/app"
    assert client.get("/app").status_code == 200


def test_next_is_honoured_but_only_locally(client: TestClient, admin_user: users.User) -> None:
    response = login(client, next_path="/admin/anvandare")
    assert response.headers["location"] == "/admin/anvandare"

    client.post("/logga-ut", data={"csrf_token": csrf_token(client)}, follow_redirects=False)
    hostile = login(client, next_path="//evil.example/ta-mig")
    assert hostile.headers["location"] == "/app"


def test_logged_in_user_is_sent_away_from_login(client: TestClient, admin_user: users.User) -> None:
    login(client)
    response = client.get("/login", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/app"


def test_logout_needs_csrf_and_revokes_the_session(
    client: TestClient, admin_user: users.User
) -> None:
    login(client)
    assert client.post("/logga-ut", data={}, follow_redirects=False).status_code == 403

    response = client.post(
        "/logga-ut", data={"csrf_token": csrf_token(client)}, follow_redirects=False
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    assert client.get("/app", follow_redirects=False).status_code == 302


# --- guards -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path", ["/app", "/byt-losenord", "/admin", "/admin/anvandare", "/static/../app"]
)
def test_html_pages_redirect_an_anonymous_visitor(client: TestClient, path: str) -> None:
    response = client.get(path, follow_redirects=False)
    assert response.status_code in {302, 404}, path
    if response.status_code == 302:
        assert response.headers["location"].startswith("/login")


@pytest.mark.parametrize("path", ["/api/password", "/api/admin/users"])
def test_api_answers_401_without_a_session(client: TestClient, path: str) -> None:
    response = client.post(path, json={})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthenticated"


def test_member_is_forbidden_from_admin_pages(as_member: TestClient) -> None:
    page = as_member.get("/admin")
    assert page.status_code == 403
    assert "behörighet" in page.text

    api = as_member.post(
        "/api/admin/users",
        json={"username": "ny", "display_name": "Ny"},
        headers={"X-CSRF-Token": csrf_token(as_member)},
    )
    assert api.status_code == 403
    assert api.json()["error"]["code"] == "forbidden"


def test_member_can_still_use_the_app(as_member: TestClient) -> None:
    assert as_member.get("/app").status_code == 200
    assert "Anna" in as_member.get("/app").text


def test_signup_does_not_exist(client: TestClient) -> None:
    assert client.get("/signup").status_code == 404
    assert client.post("/signup", data={}).status_code == 404
    assert client.get("/register").status_code == 404


def test_every_route_is_classified(client: TestClient) -> None:
    """A new route must be added to a prefix list, or this fails (see web.py)."""
    app = cast(FastAPI, client.app)
    for route in app.routes:
        path = getattr(route, "path", "")
        if not path or path == "/static":
            continue
        assert web.is_public(path) or web.is_protected(path), f"unclassified route: {path}"


def test_admin_page_shows_the_accounts(as_admin: TestClient, member_user: users.User) -> None:
    response = as_admin.get("/admin/anvandare")
    assert response.status_code == 200
    assert ADMIN_USERNAME in response.text
    assert member_user.username in response.text
    assert "csrf-token" in response.text


# --- forced password change ---------------------------------------------------------


def test_first_login_forces_a_password_change(client: TestClient, db: sqlite3.Connection) -> None:
    conn_password = generate_one_time_password()
    user = users.create_user(
        db,
        username="nykomling",
        display_name="Ny Komling",
        password=conn_password,
        now=NOW,
        must_change_password=True,
    )

    response = login(client, "nykomling", conn_password)
    assert response.status_code == 303
    assert response.headers["location"] == "/byt-losenord"

    blocked = client.get("/app", follow_redirects=False)
    assert blocked.status_code == 303
    assert blocked.headers["location"] == "/byt-losenord"

    form = client.get("/byt-losenord")
    assert form.status_code == 200
    assert "eget lösenord" in form.text or "Välj ett" in form.text

    changed = client.post(
        "/byt-losenord",
        data={
            "csrf_token": csrf_token(client),
            "current": conn_password,
            "new": "mitt-egna-losenord-1",
            "repeat": "mitt-egna-losenord-1",
        },
        follow_redirects=False,
    )
    assert changed.status_code == 303
    assert changed.headers["location"] == "/app"
    assert client.get("/app").status_code == 200

    conn = connect(cast(FastAPI, client.app).state.settings)
    try:
        stored = users.get(conn, user.id)
        assert stored is not None
        assert stored.must_change_password is False
    finally:
        conn.close()


def test_password_change_rejects_mismatch_and_wrong_current(
    client: TestClient, admin_user: users.User
) -> None:
    login(client)

    mismatch = client.post(
        "/byt-losenord",
        data={
            "csrf_token": csrf_token(client),
            "current": ADMIN_PASSWORD,
            "new": "nytt-losenord-ett",
            "repeat": "nytt-losenord-tva",
        },
    )
    assert mismatch.status_code == 400
    assert "inte lika" in mismatch.text

    wrong = client.post(
        "/byt-losenord",
        data={
            "csrf_token": csrf_token(client),
            "current": "fel-nuvarande-losenord",
            "new": "nytt-losenord-ett",
            "repeat": "nytt-losenord-ett",
        },
    )
    assert wrong.status_code == 400
    assert "stämmer inte" in wrong.text


def test_password_change_rotates_the_session(
    client: TestClient, admin_user: users.User, db: sqlite3.Connection
) -> None:
    login(client)
    old_cookie = client.cookies.get(SESSION_COOKIE)
    assert old_cookie

    response = client.post(
        "/byt-losenord",
        data={
            "csrf_token": csrf_token(client),
            "current": ADMIN_PASSWORD,
            "new": "helt-nytt-losenord-9",
            "repeat": "helt-nytt-losenord-9",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert client.cookies.get(SESSION_COOKIE) != old_cookie
    assert load_session(db, old_cookie, now=datetime.now(UTC)) is None


# --- the user data layer ------------------------------------------------------------


def test_create_user_validates_its_input(db: sqlite3.Connection) -> None:
    with pytest.raises(users.InvalidUsername):
        users.create_user(
            db,
            username="Oskar Med Mellanslag",
            display_name="X",
            password="tillräckligt-långt",
            now=NOW,
        )
    with pytest.raises(users.InvalidDisplayName):
        users.create_user(
            db, username="oskar", display_name=" ", password="tillräckligt-långt", now=NOW
        )
    with pytest.raises(users.WeakPassword):
        users.create_user(db, username="oskar", display_name="Oskar", password="kort", now=NOW)


def test_usernames_are_case_insensitive(db: sqlite3.Connection) -> None:
    created = users.create_user(
        db, username="Oskar", display_name="Oskar", password="tillräckligt-långt", now=NOW
    )
    assert created.username == "oskar"
    assert users.get_by_username(db, "OSKAR") is not None
    with pytest.raises(users.UsernameTaken):
        users.create_user(
            db, username="OSKAR", display_name="Ann", password="tillräckligt-långt", now=NOW
        )


def test_reset_password_returns_a_usable_one_time_password(db: sqlite3.Connection) -> None:
    user = _user(db)
    password = users.reset_password(db, user.id, now=NOW)

    refreshed = users.get(db, user.id)
    assert refreshed is not None and refreshed.must_change_password is True
    result = users.authenticate(db, username=user.username, password=password, now=NOW)
    assert result.status is users.LoginStatus.OK


def test_reset_password_revokes_sessions(db: sqlite3.Connection) -> None:
    user = _user(db)
    session = create_session(db, user.id, now=NOW, ttl_days=14)
    users.reset_password(db, user.id, now=NOW)
    assert load_session(db, session.token, now=NOW) is None


def test_the_last_admin_cannot_be_demoted_or_disabled(db: sqlite3.Connection) -> None:
    admin = users.create_user(
        db,
        username="enda",
        display_name="Enda Admin",
        password="tillräckligt-långt",
        now=NOW,
        is_admin=True,
    )
    with pytest.raises(users.LastAdmin):
        users.set_admin(db, admin.id, False)
    with pytest.raises(users.LastAdmin):
        users.set_disabled(db, admin.id, True, now=NOW)

    # A second admin makes the first one demotable …
    other = users.create_user(
        db,
        username="andra",
        display_name="Andra Admin",
        password="tillräckligt-långt",
        now=NOW,
        is_admin=True,
    )
    assert users.set_admin(db, admin.id, False).is_admin is False
    # … and the account that is now the only admin is protected in turn.
    with pytest.raises(users.LastAdmin):
        users.set_admin(db, other.id, False)
    with pytest.raises(users.LastAdmin):
        users.set_disabled(db, other.id, True, now=NOW)


def test_authenticate_reports_locked_after_the_limit(db: sqlite3.Connection) -> None:
    _user(db)
    for _ in range(5):
        assert (
            users.authenticate(db, username="testperson", password="fel", now=NOW).status
            is users.LoginStatus.BAD_CREDENTIALS
        )
    assert (
        users.authenticate(db, username="testperson", password="fel", now=NOW).status
        is users.LoginStatus.LOCKED
    )
    # The window slides: an hour later the door is open again.
    assert (
        users.authenticate(
            db, username="testperson", password="test-losenord-1", now=NOW + timedelta(hours=1)
        ).status
        is users.LoginStatus.OK
    )


def test_change_own_password_rejects_reuse(db: sqlite3.Connection) -> None:
    user = _user(db)
    with pytest.raises(users.WeakPassword):
        users.change_own_password(
            db, user=user, current="test-losenord-1", new="test-losenord-1", now=NOW
        )


def test_passwords_are_never_returned_by_the_data_layer(db: sqlite3.Connection) -> None:
    user = _user(db)
    assert "password_hash" not in repr(user)
    assert "test-losenord-1" not in repr(user)
    row = db.execute("SELECT password_hash FROM users WHERE id = ?", (user.id,)).fetchone()
    assert row["password_hash"].startswith("scrypt$")
    assert "test-losenord-1" not in row["password_hash"]
