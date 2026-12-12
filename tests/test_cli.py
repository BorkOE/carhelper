from __future__ import annotations

import json

import pytest

from carhelper import cli
from carhelper.config import Settings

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
