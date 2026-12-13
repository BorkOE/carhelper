from __future__ import annotations

import io
import json
import sys
from datetime import UTC, datetime

import pytest

from carhelper import cli, users
from carhelper.config import Settings
from carhelper.db import connect

TEST_SECRET_KEY = "test-secret-key-not-for-production-use-only-48ch"


@pytest.fixture
def cli_env(loaded: Settings, monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Point the CLI at the loaded fixture database through the environment."""
    monkeypatch.setenv("SECRET_KEY", TEST_SECRET_KEY)
    monkeypatch.setenv("DATA_DIR", str(loaded.data_dir))
    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    return loaded


def test_status_json_reports_the_loaded_datasets(cli_env: Settings, capsys) -> None:
    assert cli.main(["status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["miljo_rules"] == 51
    assert payload["park_sections"] == 58
    assert payload["rtree"] is True
    datasets = {row["dataset"] for row in payload["datasets"]}
    assert datasets == {"miljoparkering", "parkeringsavgifter"}


def test_near_json_prints_the_other_kerb(cli_env: Settings, capsys) -> None:
    assert cli.main(["near", "--lat", "55.602857", "--lon", "12.977609", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)

    miljo = {hit["gid"]: hit for hit in payload["miljo"]}
    assert miljo[3930620]["distance_m"] == 0.0
    assert miljo[3930921]["distance_m"] == pytest.approx(7.4, abs=0.2)
    assert miljo[3930921]["day"] == 15
    assert miljo[3930921]["next_ban"].startswith("2026-12-15T08:00")
    assert payload["sections"][0]["gid"] == 1060


def test_near_text_is_readable(cli_env: Settings, capsys) -> None:
    assert cli.main(["near", "--lat", "55.602857", "--lon", "12.977609"]) == 0
    out = capsys.readouterr().out

    assert "miljöparkering: 2" in out
    assert "gid 3930921" in out
    assert "den 15:e 08–12" in out
    assert "GK-Z" in out


def test_bad_source_argument_is_a_usage_error(cli_env: Settings, capsys) -> None:
    assert cli.main(["ingest", "--source", "nope"]) == 2
    assert "--source expects" in capsys.readouterr().err


def test_missing_secret_is_a_one_line_error(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.setenv("DATA_DIR", "/tmp/carhelper-no-secret")
    assert cli.main(["status"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("carhelper: SECRET_KEY is not set")
    assert err.count("\n") == 1


# --- create-admin (phase 3) ---------------------------------------------------------


def _created_user(settings: Settings, username: str = "oskar") -> users.User:
    conn = connect(settings)
    try:
        user = users.get_by_username(conn, username)
        assert user is not None
        return user
    finally:
        conn.close()


def test_create_admin_from_the_environment(
    cli_env: Settings, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setenv(cli.ADMIN_PASSWORD_ENV, "forsta-admin-losenord")
    assert cli.main(["create-admin", "--username", "oskar", "--display-name", "Oskar Ek"]) == 0
    out = capsys.readouterr().out
    assert "ok: admin oskar skapad" in out
    assert "forsta-admin-losenord" not in out  # never echoed

    user = _created_user(cli_env)
    assert user.is_admin is True
    assert user.display_name == "Oskar Ek"
    assert user.must_change_password is False  # the admin chose this password themselves

    conn = connect(cli_env)
    try:
        result = users.authenticate(
            conn, username="oskar", password="forsta-admin-losenord", now=datetime.now(UTC)
        )
    finally:
        conn.close()
    assert result.status is users.LoginStatus.OK


def test_create_admin_reads_the_password_from_stdin(
    cli_env: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(cli.ADMIN_PASSWORD_ENV, raising=False)
    monkeypatch.setattr(sys, "stdin", io.StringIO("losenord-fran-stdin\n"))
    assert cli.main(["create-admin", "--username", "oskar"]) == 0

    conn = connect(cli_env)
    try:
        result = users.authenticate(
            conn, username="oskar", password="losenord-fran-stdin", now=datetime.now(UTC)
        )
    finally:
        conn.close()
    assert result.status is users.LoginStatus.OK


def test_create_admin_without_a_password_is_a_usage_error(
    cli_env: Settings, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.delenv(cli.ADMIN_PASSWORD_ENV, raising=False)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert cli.main(["create-admin", "--username", "oskar"]) == 2
    assert cli.ADMIN_PASSWORD_ENV in capsys.readouterr().err


def test_create_admin_refuses_a_second_admin_without_force(
    cli_env: Settings, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setenv(cli.ADMIN_PASSWORD_ENV, "forsta-admin-losenord")
    assert cli.main(["create-admin", "--username", "oskar"]) == 0
    capsys.readouterr()

    assert cli.main(["create-admin", "--username", "annan"]) == 2
    err = capsys.readouterr().err
    assert "det finns redan 1 admin" in err
    assert "--force" in err


def test_create_admin_force_updates_an_existing_account(
    cli_env: Settings, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setenv(cli.ADMIN_PASSWORD_ENV, "forsta-admin-losenord")
    assert cli.main(["create-admin", "--username", "oskar"]) == 0
    capsys.readouterr()

    monkeypatch.setenv(cli.ADMIN_PASSWORD_ENV, "andra-admin-losenordet")
    assert cli.main(["create-admin", "--username", "oskar", "--force"]) == 0
    out = capsys.readouterr().out
    assert "lösenord uppdaterat" in out

    conn = connect(cli_env)
    try:
        old = users.authenticate(
            conn, username="oskar", password="forsta-admin-losenord", now=datetime.now(UTC)
        )
        new = users.authenticate(
            conn, username="oskar", password="andra-admin-losenordet", now=datetime.now(UTC)
        )
    finally:
        conn.close()
    assert old.status is not users.LoginStatus.OK
    assert new.status is users.LoginStatus.OK


def test_create_admin_never_accepts_a_password_on_the_command_line(cli_env: Settings) -> None:
    """argv is world-readable via ps, so there is deliberately no --password flag."""
    with pytest.raises(SystemExit):
        cli.main(["create-admin", "--username", "oskar", "--password", "hemligt-losenord"])


# --- create-car (phase 4) -----------------------------------------------------------


def test_create_car_needs_the_owner_to_exist(cli_env: Settings, capsys) -> None:
    assert cli.main(["create-car", "--name", "Volvon", "--owner", "finnsinte"]) == 2
    assert "finns inte" in capsys.readouterr().err


def test_create_car_makes_the_owner_and_prints_the_code(
    cli_env: Settings, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    from carhelper import cars

    monkeypatch.setenv(cli.ADMIN_PASSWORD_ENV, "forsta-admin-losenord")
    assert cli.main(["create-admin", "--username", "oskar"]) == 0
    capsys.readouterr()

    assert (
        cli.main(
            [
                "create-car",
                "--name",
                "Volvon",
                "--owner",
                "oskar",
                "--permit-area",
                "GK-Z",
                "--plate",
                "abc 123",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "Volvon" in out and "GK-Z" in out

    conn = connect(cli_env)
    try:
        owner = users.get_by_username(conn, "oskar")
        assert owner is not None
        listed = cars.list_for_user(conn, owner.id)
        assert len(listed) == 1
        assert listed[0].car.plate == "ABC 123"
        assert listed[0].role == "owner"
    finally:
        conn.close()
