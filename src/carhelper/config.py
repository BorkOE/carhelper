"""Configuration: one frozen Settings object, loaded from the environment.

Rules (PLAN.md §3 D? and "hard rules"):

* A missing or weak secret fails at boot with a one-line message that says how to
  generate a good one — never a silent default.
* Every tunable from PLAN.md §9.1 is here with the documented default, so the rest of
  the code never reads ``os.environ`` directly.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import __version__

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_DIR = PROJECT_ROOT / "data"
DEFAULT_TIMEZONE = "Europe/Stockholm"
MIN_SECRET_LENGTH = 32

SECRET_HINT = 'Generate one with: python -c "import secrets; print(secrets.token_urlsafe(48))"'


class ConfigError(RuntimeError):
    """Raised at boot when the environment cannot produce a usable Settings."""


def load_dotenv(path: Path, env: dict[str, str] | None = None) -> bool:
    """Load a ``.env`` file into ``env`` without overriding variables already set.

    Deliberately tiny (no python-dotenv): ``KEY=value`` lines, ``#`` comments, optional
    surrounding quotes. Returns True when the file was read.
    """
    target = os.environ if env is None else env
    if not path.is_file():
        return False
    for line_no, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            raise ConfigError(f"{path}:{line_no}: expected KEY=value, got {raw!r}")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        target.setdefault(key, value)
    return True


def _raw(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def _text(env: Mapping[str, str], name: str, default: str | None = None) -> str | None:
    return _raw(env, name) or default


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = _raw(env, name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


def _float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = _raw(env, name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = _raw(env, name)
    if raw is None:
        return default
    lowered = raw.lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be a boolean (true/false), got {raw!r}")


def _clock(env: Mapping[str, str], name: str, default: time) -> time:
    raw = _raw(env, name)
    if raw is None:
        return default
    try:
        hours, _, minutes = raw.partition(":")
        return time(int(hours), int(minutes))
    except ValueError as exc:
        raise ConfigError(f"{name} must be a local time HH:MM, got {raw!r}") from exc


@dataclass(frozen=True)
class Settings:
    """Everything the app reads from its environment, parsed once at boot."""

    secret_key: str
    data_dir: Path = DEFAULT_DATA_DIR
    database_path: Path = DEFAULT_DATA_DIR / "carhelper.db"
    timezone: str = DEFAULT_TIMEZONE
    tz: ZoneInfo = field(default_factory=lambda: ZoneInfo(DEFAULT_TIMEZONE))

    host: str = "0.0.0.0"
    port: int = 8000
    log_level: str = "INFO"
    worker_enabled: bool = True
    version: str = __version__

    # Auth and sessions (§10: 5 failures per username/IP per 15 min; D9: server sessions)
    session_ttl_days: int = 14
    login_max_attempts: int = 5
    login_lockout_minutes: int = 15
    # Always true in production (HTTPS only); tests and plain-http LAN checks set it false.
    cookie_secure: bool = True

    # PLAN.md §9.1 tunables
    permit_max_days: int = 7
    warn_chill_local_time: time = time(18, 0)
    warn_chill_days_before: int = 1
    warn_critical_hours_before: int = 4
    warn_critical_earliest_local: time = time(7, 0)
    geo_miljo_radius_m: float = 20.0
    geo_section_radius_m: float = 15.0
    geo_confirm_same_curb_m: float = 4.0
    geo_conservative_radius_m: float = 12.0
    gps_sample_seconds: int = 8
    gps_min_samples: int = 3
    gps_max_accuracy_m: float = 40.0
    ingest_refresh_hours: int = 24
    # The map basemap (Q7): OpenStreetMap's public tiles by default, with attribution
    # rendered by Leaflet. A private tile cache is a config change, not a code change.
    map_tile_url: str = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
    map_attribution: str = (
        '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>'
    )

    # Notification channels (optional until phase 5)
    vapid_public_key: str | None = None
    vapid_private_key: str | None = None
    vapid_subject: str | None = None
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = None
    smtp_from: str | None = None
    smtp_starttls: bool = True
    # Used only to write an absolute link into an email; empty means "link-less email".
    public_base_url: str = ""

    @classmethod
    def load(
        cls, env: Mapping[str, str] | None = None, dotenv_path: Path | None = None
    ) -> Settings:
        """Build Settings from ``env`` (default ``os.environ``), after reading ``.env``."""
        if env is None:
            env = dict(os.environ)
            load_dotenv(dotenv_path or (PROJECT_ROOT / ".env"), env)

        secret_key = _raw(env, "SECRET_KEY")
        if secret_key is None:
            raise ConfigError(f"SECRET_KEY is not set. {SECRET_HINT}")
        if len(secret_key) < MIN_SECRET_LENGTH:
            raise ConfigError(
                f"SECRET_KEY must be at least {MIN_SECRET_LENGTH} characters. {SECRET_HINT}"
            )

        timezone = _text(env, "TZ", DEFAULT_TIMEZONE) or DEFAULT_TIMEZONE
        try:
            tz = ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ConfigError(
                f"TZ must be an IANA time zone (e.g. Europe/Stockholm), got {timezone!r}"
            ) from exc

        data_dir = Path(
            _text(env, "DATA_DIR", str(DEFAULT_DATA_DIR)) or DEFAULT_DATA_DIR
        ).expanduser()
        database_path = Path(
            _text(env, "DATABASE_PATH", str(data_dir / "carhelper.db")) or data_dir / "carhelper.db"
        ).expanduser()

        settings = cls(
            secret_key=secret_key,
            data_dir=data_dir,
            database_path=database_path,
            timezone=timezone,
            tz=tz,
            host=_text(env, "HOST", "0.0.0.0") or "0.0.0.0",
            port=_int(env, "PORT", 8000),
            log_level=(_text(env, "LOG_LEVEL", "INFO") or "INFO").upper(),
            worker_enabled=_bool(env, "WORKER_ENABLED", True),
            session_ttl_days=_int(env, "SESSION_TTL_DAYS", 14),
            login_max_attempts=_int(env, "LOGIN_MAX_ATTEMPTS", 5),
            login_lockout_minutes=_int(env, "LOGIN_LOCKOUT_MINUTES", 15),
            cookie_secure=_bool(env, "COOKIE_SECURE", True),
            permit_max_days=_int(env, "PERMIT_MAX_DAYS", 7),
            warn_chill_local_time=_clock(env, "WARN_CHILL_LOCAL_TIME", time(18, 0)),
            warn_chill_days_before=_int(env, "WARN_CHILL_DAYS_BEFORE", 1),
            warn_critical_hours_before=_int(env, "WARN_CRITICAL_HOURS_BEFORE", 4),
            warn_critical_earliest_local=_clock(env, "WARN_CRITICAL_EARLIEST_LOCAL", time(7, 0)),
            geo_miljo_radius_m=_float(env, "GEO_MILJO_RADIUS_M", 20.0),
            geo_section_radius_m=_float(env, "GEO_SECTION_RADIUS_M", 15.0),
            geo_confirm_same_curb_m=_float(env, "GEO_CONFIRM_SAME_CURB_M", 4.0),
            geo_conservative_radius_m=_float(env, "GEO_CONSERVATIVE_RADIUS_M", 12.0),
            gps_sample_seconds=_int(env, "GPS_SAMPLE_SECONDS", 8),
            gps_min_samples=_int(env, "GPS_MIN_SAMPLES", 3),
            gps_max_accuracy_m=_float(env, "GPS_MAX_ACCURACY_M", 40.0),
            ingest_refresh_hours=_int(env, "INGEST_REFRESH_HOURS", 24),
            map_tile_url=_text(
                env, "MAP_TILE_URL", "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
            )
            or "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
            map_attribution=_text(
                env,
                "MAP_ATTRIBUTION",
                '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
            )
            or '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
            vapid_public_key=_raw(env, "VAPID_PUBLIC_KEY"),
            vapid_private_key=_raw(env, "VAPID_PRIVATE_KEY"),
            vapid_subject=_raw(env, "VAPID_SUBJECT"),
            smtp_host=_raw(env, "SMTP_HOST"),
            smtp_port=_int(env, "SMTP_PORT", 587),
            smtp_user=_raw(env, "SMTP_USER"),
            smtp_password=_raw(env, "SMTP_PASSWORD"),
            smtp_from=_raw(env, "SMTP_FROM"),
            smtp_starttls=_bool(env, "SMTP_STARTTLS", True),
            public_base_url=_text(env, "PUBLIC_BASE_URL", "") or "",
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        """Cross-field checks that a single value cannot express."""
        if not (1 <= self.permit_max_days <= 30):
            raise ConfigError("PERMIT_MAX_DAYS must be between 1 and 30")
        if not (1 <= self.session_ttl_days <= 365):
            raise ConfigError("SESSION_TTL_DAYS must be between 1 and 365")
        if not (1 <= self.login_max_attempts <= 100):
            raise ConfigError("LOGIN_MAX_ATTEMPTS must be between 1 and 100")
        if not (1 <= self.login_lockout_minutes <= 1440):
            raise ConfigError("LOGIN_LOCKOUT_MINUTES must be between 1 and 1440")
        if not (0 <= self.warn_critical_hours_before <= 24):
            raise ConfigError("WARN_CRITICAL_HOURS_BEFORE must be between 0 and 24")
        if not (0 <= self.warn_chill_days_before <= 7):
            raise ConfigError("WARN_CHILL_DAYS_BEFORE must be between 0 and 7")
        if not (1 <= self.gps_min_samples <= 50):
            raise ConfigError("GPS_MIN_SAMPLES must be between 1 and 50")
        if not (1 <= self.gps_sample_seconds <= 60):
            raise ConfigError("GPS_SAMPLE_SECONDS must be between 1 and 60")
        if self.geo_conservative_radius_m > self.geo_miljo_radius_m:
            raise ConfigError(
                "GEO_CONSERVATIVE_RADIUS_M must not exceed GEO_MILJO_RADIUS_M "
                "(a fallback radius wider than the candidate radius cannot work)"
            )
        if bool(self.vapid_public_key) != bool(self.vapid_private_key):
            raise ConfigError("VAPID_PUBLIC_KEY and VAPID_PRIVATE_KEY must be set together")
        if self.vapid_private_key and not self.vapid_subject:
            raise ConfigError("VAPID_SUBJECT is required when VAPID keys are configured")
        if self.smtp_host and not self.smtp_from:
            raise ConfigError("SMTP_FROM is required when SMTP_HOST is set")

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
