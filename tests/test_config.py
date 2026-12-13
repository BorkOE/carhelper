from __future__ import annotations

import tomllib
from datetime import time
from pathlib import Path

import pytest

from carhelper import __version__
from carhelper.config import ConfigError, Settings, load_dotenv

# 48 characters, deterministic, obviously not a production secret (mirrors tests/conftest.py).
TEST_SECRET_KEY = "test-secret-key-not-for-production-use-only-48ch"
BASE_ENV = {"SECRET_KEY": TEST_SECRET_KEY}


def test_missing_secret_fails_with_generation_hint(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as excinfo:
        Settings.load(env={}, dotenv_path=tmp_path / "absent.env")
    message = str(excinfo.value)
    assert "SECRET_KEY" in message
    assert "secrets.token_urlsafe" in message


def test_short_secret_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="at least 32 characters"):
        Settings.load(env={"SECRET_KEY": "too-short"}, dotenv_path=tmp_path / "absent.env")


def test_plan_defaults_are_the_documented_ones(tmp_path: Path) -> None:
    settings = Settings.load(env=BASE_ENV, dotenv_path=tmp_path / "absent.env")
    # PLAN.md §9.1 — every tunable's documented default.
    assert settings.permit_max_days == 7
    assert settings.warn_chill_local_time == time(18, 0)
    assert settings.warn_chill_days_before == 1
    assert settings.warn_critical_hours_before == 4
    assert settings.warn_critical_earliest_local == time(7, 0)
    assert settings.geo_miljo_radius_m == 20.0
    assert settings.geo_section_radius_m == 15.0
    assert settings.geo_confirm_same_curb_m == 4.0
    assert settings.geo_conservative_radius_m == 12.0
    assert settings.gps_sample_seconds == 8
    assert settings.gps_min_samples == 3
    assert settings.gps_max_accuracy_m == 40.0
    assert settings.ingest_refresh_hours == 24
    assert settings.timezone == "Europe/Stockholm"
    assert settings.tz.key == "Europe/Stockholm"
    # Auth and sessions (§9.1, §10, D9).
    assert settings.session_ttl_days == 14
    assert settings.login_max_attempts == 5
    assert settings.login_lockout_minutes == 15
    assert settings.cookie_secure is True


def test_tunables_are_overridable(tmp_path: Path) -> None:
    settings = Settings.load(
        env={
            **BASE_ENV,
            "WARN_CHILL_LOCAL_TIME": "17:30",
            "GEO_CONSERVATIVE_RADIUS_M": "10",
            "WORKER_ENABLED": "false",
            "TZ": "Europe/Stockholm",
        },
        dotenv_path=tmp_path / "absent.env",
    )
    assert settings.warn_chill_local_time == time(17, 30)
    assert settings.geo_conservative_radius_m == 10.0
    assert settings.worker_enabled is False


def test_unknown_timezone_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="TZ must be an IANA time zone"):
        Settings.load(env={**BASE_ENV, "TZ": "Mars/Olympus"}, dotenv_path=tmp_path / "absent.env")


def test_non_numeric_tunable_names_itself(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="PERMIT_MAX_DAYS must be an integer"):
        Settings.load(
            env={**BASE_ENV, "PERMIT_MAX_DAYS": "seven"}, dotenv_path=tmp_path / "absent.env"
        )


def test_half_configured_vapid_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="VAPID_PUBLIC_KEY and VAPID_PRIVATE_KEY"):
        Settings.load(
            env={**BASE_ENV, "VAPID_PRIVATE_KEY": "abc"}, dotenv_path=tmp_path / "absent.env"
        )


def test_conservative_radius_may_not_exceed_candidate_radius(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="GEO_CONSERVATIVE_RADIUS_M"):
        Settings.load(
            env={
                **BASE_ENV,
                "GEO_MILJO_RADIUS_M": "10",
                "GEO_CONSERVATIVE_RADIUS_M": "12",
            },
            dotenv_path=tmp_path / "absent.env",
        )


def test_dotenv_is_read_but_never_overrides_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "# comment\n"
        f"SECRET_KEY={TEST_SECRET_KEY}\n"
        "PERMIT_MAX_DAYS=5\n"
        'WARN_CHILL_LOCAL_TIME="19:15"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("PERMIT_MAX_DAYS", raising=False)
    monkeypatch.delenv("WARN_CHILL_LOCAL_TIME", raising=False)
    monkeypatch.setenv("PERMIT_MAX_DAYS", "9")

    settings = Settings.load(env=None, dotenv_path=dotenv)

    assert settings.permit_max_days == 9  # real env wins
    assert settings.warn_chill_local_time == time(19, 15)  # only in the file


def test_load_dotenv_ignores_missing_file(tmp_path: Path) -> None:
    assert load_dotenv(tmp_path / "nope.env", {}) is False


def test_ensure_dirs_creates_data_dir(tmp_path: Path) -> None:
    settings = Settings.load(
        env={**BASE_ENV, "DATA_DIR": str(tmp_path / "nested" / "data")},
        dotenv_path=tmp_path / "absent.env",
    )
    settings.ensure_dirs()
    assert settings.data_dir.is_dir()
    assert settings.database_path.parent.is_dir()


def test_package_version_matches_pyproject() -> None:
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    assert data["project"]["version"] == __version__
