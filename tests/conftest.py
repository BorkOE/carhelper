from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from carhelper import security, users
from carhelper.app import create_app
from carhelper.config import Settings
from carhelper.db import connect, init_db
from carhelper.ingest import ingest

# 48 characters, deterministic, obviously not a production secret.
TEST_SECRET_KEY = "test-secret-key-not-for-production-use-only-48ch"

ADMIN_USERNAME = "oskar"
ADMIN_PASSWORD = "admin-losenord-123"
MEMBER_USERNAME = "anna"
MEMBER_PASSWORD = "medlem-losenord-123"

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"
MINI_MILJO = FIXTURE_DIR / "mini_miljo.geojson"
MINI_PARKAVG = FIXTURE_DIR / "mini_parkavg.geojson"
AREA_CODES = FIXTURE_DIR / "area_codes.json"


@pytest.fixture(autouse=True)
def cheap_scrypt(monkeypatch: pytest.MonkeyPatch) -> None:
    """scrypt with n=2^15 costs ~100 ms; the suite hashes dozens of passwords.

    The hash string carries its parameters, so the format is still exercised; one test in
    ``test_auth.py`` asserts the module still *defaults* to the documented cost.
    """
    monkeypatch.setattr(security, "SCRYPT_N", 2**12)


def build_settings(tmp_path: Path, **overrides: str) -> Settings:
    env = {
        "SECRET_KEY": TEST_SECRET_KEY,
        "DATA_DIR": str(tmp_path / "data"),
        "LOG_LEVEL": "WARNING",
        # httpx (like a browser) will not send a Secure cookie over http, and TestClient
        # speaks plain http. Production keeps the setting on; a test asserts that default.
        "COOKIE_SECURE": "false",
        # No background ticker in the suite: the worker has its own tests with a fake clock,
        # and a live loop here would race every assertion about what was sent.
        "WORKER_ENABLED": "false",
    }
    env.update(overrides)
    return Settings.load(env=env, dotenv_path=tmp_path / "absent.env")


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return build_settings(tmp_path)


@pytest.fixture
def mini_sources() -> dict[str, str]:
    return {
        "miljoparkering": f"file:{MINI_MILJO}",
        "parkeringsavgifter": f"file:{MINI_PARKAVG}",
    }


@pytest.fixture
def loaded(settings: Settings, mini_sources: dict[str, str]) -> Settings:
    """A database loaded with the committed mini fixtures (no network)."""
    ingest(settings, sources=mini_sources, enforce_floor=False)
    return settings


@pytest.fixture
def db(settings: Settings):
    """A live connection to a schema-applied database, for the data-layer tests."""
    init_db(settings)
    conn = connect(settings)
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def admin_user(db) -> users.User:
    return users.create_user(
        db,
        username=ADMIN_USERNAME,
        display_name="Oskar",
        password=ADMIN_PASSWORD,
        now=datetime.now(UTC),
        is_admin=True,
    )


@pytest.fixture
def member_user(db) -> users.User:
    return users.create_user(
        db,
        username=MEMBER_USERNAME,
        display_name="Anna Andersson",
        password=MEMBER_PASSWORD,
        now=datetime.now(UTC),
    )


@pytest.fixture
def client(settings: Settings):
    with TestClient(create_app(settings)) as test_client:
        yield test_client


def csrf_token(client: TestClient) -> str:
    """The double-submit token out of the cookie the first GET sets."""
    token = client.cookies.get(security.CSRF_COOKIE)
    assert token, "no CSRF cookie — fetch a page first"
    return token


def login(
    client: TestClient,
    username: str = ADMIN_USERNAME,
    password: str = ADMIN_PASSWORD,
    *,
    next_path: str = "",
):
    """Log in through the real form. Returns the response with redirects not followed."""
    client.get("/login")
    return client.post(
        "/login",
        data={
            "csrf_token": csrf_token(client),
            "username": username,
            "password": password,
            "next": next_path,
        },
        follow_redirects=False,
    )


@pytest.fixture
def as_admin(client: TestClient, admin_user: users.User) -> TestClient:
    response = login(client)
    assert response.status_code == 303, response.text
    return client


@pytest.fixture
def as_member(client: TestClient, member_user: users.User) -> TestClient:
    """A **separate** browser for the member.

    Two fixtures over the same TestClient would share one cookie jar, so "as_member" would
    silently replace the admin's session and every assertion about who sees what would be
    testing the same person twice.
    """
    other = TestClient(client.app)
    response = login(other, MEMBER_USERNAME, MEMBER_PASSWORD)
    assert response.status_code == 303, response.text
    return other
