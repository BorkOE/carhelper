from __future__ import annotations

from fastapi.testclient import TestClient

from carhelper import __version__
from carhelper.app import create_app
from carhelper.config import Settings

DISCLAIMER = "Obs, använd på egen risk"


def test_healthz_reports_version_and_request_id(client: TestClient) -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["version"] == __version__
    assert "dataset_age_hours" in body
    assert body["uptime_seconds"] >= 0

    request_id = response.headers["X-Request-ID"]
    assert len(request_id) == 12
    assert all(char in "0123456789abcdef" for char in request_id)


def test_healthz_reports_the_age_of_the_loaded_geodata(loaded: Settings) -> None:
    with TestClient(create_app(loaded)) as client:
        response = client.get("/healthz")
    assert response.status_code == 200
    age = response.json()["dataset_age_hours"]
    assert age is not None
    assert 0 <= age < 1  # just loaded by the fixture


def test_root_sends_an_anonymous_visitor_to_the_login_page(client: TestClient) -> None:
    """§7.1: `/` only decides where to send you."""
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/login"


def test_login_page_carries_the_design_doc_copy(client: TestClient) -> None:
    response = client.get("/login")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    body = response.text
    assert "Vart fan" in body
    assert "parkeringsböter" in body
    assert DISCLAIMER in body
    assert "Användarnamn" in body and "Lösenord" in body
    assert f">{__version__}<" in body


def test_login_page_sets_the_csrf_cookie(client: TestClient) -> None:
    response = client.get("/login")
    header = response.headers["set-cookie"]
    assert "ch_csrf=" in header
    assert "HttpOnly" in header
    assert "SameSite=lax" in header


def test_static_css_is_served(client: TestClient) -> None:
    response = client.get("/static/style.css")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/css")
    assert "--accent" in response.text


def test_unknown_page_renders_html_404(client: TestClient) -> None:
    response = client.get("/finns-inte")
    assert response.status_code == 404
    assert "404" in response.text
    assert DISCLAIMER in response.text


def test_unknown_api_path_answers_json_404(client: TestClient) -> None:
    response = client.get("/api/finns-inte")
    assert response.status_code == 404
    assert response.json() == {"error": {"code": "404", "message": "Sidan finns inte."}}


def test_api_404_is_not_swallowed_by_the_catch_all_handler(client: TestClient) -> None:
    """A catch-all Exception handler must not turn routing misses into 500s."""
    for path in ("/api/a", "/api/b/c"):
        response = client.get(path)
        assert response.status_code == 404, path
