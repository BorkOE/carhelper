from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from carhelper.app import create_app
from carhelper.config import Settings
from carhelper.ingest import ingest

# 48 characters, deterministic, obviously not a production secret.
TEST_SECRET_KEY = "test-secret-key-not-for-production-use-only-48ch"

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"
MINI_MILJO = FIXTURE_DIR / "mini_miljo.geojson"
MINI_PARKAVG = FIXTURE_DIR / "mini_parkavg.geojson"
AREA_CODES = FIXTURE_DIR / "area_codes.json"


def build_settings(tmp_path: Path, **overrides: str) -> Settings:
    env = {
        "SECRET_KEY": TEST_SECRET_KEY,
        "DATA_DIR": str(tmp_path / "data"),
        "LOG_LEVEL": "WARNING",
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
def client(settings: Settings):
    with TestClient(create_app(settings)) as test_client:
        yield test_client
