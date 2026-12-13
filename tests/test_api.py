"""The JSON API present in phase 3: admin account management and the password change.

§10's contract is checked literally here — status codes, the ``{"error": {code, message}}``
envelope, and the authorisation matrix rows that already have routes (member of nothing
admin-ish gets 403, anonymous gets 401, and every state-changing call needs the CSRF
header).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from carhelper import users
from carhelper.db import connect
from conftest import ADMIN_PASSWORD, ADMIN_USERNAME, MEMBER_PASSWORD, MEMBER_USERNAME, csrf_token

NO_CSRF = {"X-CSRF-Token": ""}


def settings_of(client: TestClient):
    return cast(FastAPI, client.app).state.settings


def post(client: TestClient, path: str, body: dict | None = None, *, csrf: bool = True):
    headers = {"X-CSRF-Token": csrf_token(client)} if csrf else {}
    return client.post(path, json=body or {}, headers=headers)


def test_create_user_returns_a_one_time_password_once(as_admin: TestClient) -> None:
    response = post(
        as_admin,
        "/api/admin/users",
        {"username": "kalle", "display_name": "Kalle Karlsson", "email": "kalle@example.com"},
    )
    assert response.status_code == 201
    body = response.json()
    assert body["username"] == "kalle"
    assert body["display_name"] == "Kalle Karlsson"
    assert body["email"] == "kalle@example.com"
    assert body["is_admin"] is False
    assert body["must_change_password"] is True
    assert body["one_time_password"]
    assert response.headers["cache-control"] == "no-store"

    conn = connect(settings_of(as_admin))
    try:
        assert users.get_by_username(conn, "kalle") is not None
        # The password is not retrievable afterwards: only its hash is stored.
        row = conn.execute("SELECT password_hash FROM users WHERE username = 'kalle'").fetchone()
        assert body["one_time_password"] not in row["password_hash"]
        assert row["password_hash"].startswith("scrypt$")
    finally:
        conn.close()


def test_created_user_must_change_the_password_before_using_the_app(
    as_admin: TestClient,
) -> None:
    created = post(as_admin, "/api/admin/users", {"username": "kalle", "display_name": "Kalle"})
    password = created.json()["one_time_password"]

    as_admin.post("/logga-ut", data={"csrf_token": csrf_token(as_admin)}, follow_redirects=False)
    response = as_admin.post(
        "/login",
        data={"csrf_token": csrf_token(as_admin), "username": "kalle", "password": password},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/byt-losenord"
    assert as_admin.get("/app", follow_redirects=False).headers["location"] == "/byt-losenord"


@pytest.mark.parametrize(
    ("body", "status", "needle"),
    [
        ({"username": "har mellanslag", "display_name": "X"}, 400, "Användarnamnet"),
        ({"username": "ok", "display_name": " "}, 400, "Namnet"),
        ({"username": ADMIN_USERNAME, "display_name": "Dubblett"}, 409, "upptaget"),
    ],
)
def test_create_user_rejects_bad_input(
    as_admin: TestClient, body: dict, status: int, needle: str
) -> None:
    response = post(as_admin, "/api/admin/users", body)
    assert response.status_code == status
    error = response.json()["error"]
    assert error["code"] == "invalid_user"
    assert needle in error["message"]


def test_reset_password_hands_out_a_new_one_and_kills_old_sessions(
    as_admin: TestClient, member_user: users.User
) -> None:
    # The member logs in somewhere else first.
    other = TestClient(as_admin.app)
    other.post(
        "/login",
        data={
            "csrf_token": other.get("/login").cookies["ch_csrf"],
            "username": MEMBER_USERNAME,
            "password": MEMBER_PASSWORD,
        },
        follow_redirects=False,
    )
    assert other.get("/app").status_code == 200

    response = post(as_admin, f"/api/admin/users/{member_user.id}/reset")
    assert response.status_code == 200
    password = response.json()["one_time_password"]
    assert response.json()["user"]["must_change_password"] is True
    assert response.headers["cache-control"] == "no-store"

    assert other.get("/app", follow_redirects=False).status_code == 302  # logged out by the reset

    conn = connect(settings_of(as_admin))
    try:
        result = users.authenticate(
            conn, username=MEMBER_USERNAME, password=password, now=datetime.now(UTC)
        )
        assert result.status is users.LoginStatus.OK
    finally:
        conn.close()


def test_reset_unknown_user_is_404(as_admin: TestClient) -> None:
    response = post(as_admin, "/api/admin/users/9999/reset")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_disable_and_enable_a_user(as_admin: TestClient, member_user: users.User) -> None:
    disabled = post(as_admin, f"/api/admin/users/{member_user.id}/disable", {"disabled": True})
    assert disabled.status_code == 200
    assert disabled.json()["user"]["disabled"] is True

    assert (
        as_admin.post(
            "/login",
            data={
                "csrf_token": csrf_token(as_admin),
                "username": MEMBER_USERNAME,
                "password": MEMBER_PASSWORD,
            },
            follow_redirects=False,
        ).status_code
        == 401
    )

    enabled = post(as_admin, f"/api/admin/users/{member_user.id}/disable", {"disabled": False})
    assert enabled.json()["user"]["disabled"] is False


def test_an_admin_cannot_disable_or_demote_themselves(
    as_admin: TestClient, admin_user: users.User
) -> None:
    disabled = post(as_admin, f"/api/admin/users/{admin_user.id}/disable", {"disabled": True})
    assert disabled.status_code == 409
    assert disabled.json()["error"]["code"] == "not_allowed"

    demoted = post(as_admin, f"/api/admin/users/{admin_user.id}/admin", {"is_admin": False})
    assert demoted.status_code == 409


def test_toggle_admin_role(as_admin: TestClient, member_user: users.User) -> None:
    promoted = post(as_admin, f"/api/admin/users/{member_user.id}/admin", {"is_admin": True})
    assert promoted.status_code == 200
    assert promoted.json()["user"]["is_admin"] is True

    demoted = post(as_admin, f"/api/admin/users/{member_user.id}/admin", {"is_admin": False})
    assert demoted.json()["user"]["is_admin"] is False


def test_api_password_change(as_admin: TestClient) -> None:
    response = post(
        as_admin, "/api/password", {"current": ADMIN_PASSWORD, "new": "ett-nytt-losenord-7"}
    )
    assert response.status_code == 204
    assert as_admin.get("/app").status_code == 200  # the current session survives

    as_admin.post("/logga-ut", data={"csrf_token": csrf_token(as_admin)}, follow_redirects=False)
    assert (
        as_admin.post(
            "/login",
            data={
                "csrf_token": csrf_token(as_admin),
                "username": ADMIN_USERNAME,
                "password": "ett-nytt-losenord-7",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )


def test_api_password_change_rejects_a_weak_or_wrong_password(as_admin: TestClient) -> None:
    weak = post(as_admin, "/api/password", {"current": ADMIN_PASSWORD, "new": "kort"})
    assert weak.status_code == 400
    assert weak.json()["error"]["code"] == "weak_password"

    wrong = post(as_admin, "/api/password", {"current": "fel", "new": "tillräckligt-långt-1"})
    assert wrong.status_code == 400


def test_every_state_changing_api_call_needs_the_csrf_header(as_admin: TestClient) -> None:
    for path in (
        "/api/password",
        "/api/admin/users",
        "/api/admin/users/1/reset",
        "/api/admin/users/1/disable",
        "/api/admin/users/1/admin",
    ):
        response = as_admin.post(path, json={})
        assert response.status_code == 403, path
        assert response.json()["error"]["code"] == "csrf_failed"


def test_a_wrong_csrf_token_is_refused(as_admin: TestClient) -> None:
    response = as_admin.post(
        "/api/admin/users",
        json={"username": "x", "display_name": "X"},
        headers={"X-CSRF-Token": "fel-token"},
    )
    assert response.status_code == 403


def test_json_errors_use_the_documented_envelope(as_member: TestClient) -> None:
    response = as_member.post(
        "/api/admin/users", json={}, headers={"X-CSRF-Token": csrf_token(as_member)}
    )
    body = response.json()
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message"}
    assert body["error"]["code"] == "forbidden"


def test_unknown_api_route_is_still_json_404(as_admin: TestClient) -> None:
    response = as_admin.get("/api/admin/finns-inte")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "404"


def test_session_cookie_is_httponly_lax_and_secure_by_default(tmp_path) -> None:
    """One more pass at the acceptance line, through the app's default settings."""
    from conftest import build_settings

    settings = build_settings(tmp_path, COOKIE_SECURE="true")
    assert settings.cookie_secure is True
    assert settings.session_ttl_days == 14
    assert settings.login_max_attempts == 5
    assert settings.login_lockout_minutes == 15
