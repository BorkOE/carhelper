"""Admin: the dashboard, the accounts, the data's health and the feedback inbox (phase 7).

One module for one domain, like ``garage.py`` for cars — ``auth.py`` keeps identity (login,
logout, password) and everything that answers "is this install healthy?" lives here.

The dashboard is a **reading**, not a decoration: every number is a query against the same
database the app serves from, so "dataset age" on the page is the age the deadline engine
actually used. The one piece of state this module writes is the ingest request: pressing
"Uppdatera nu" sets a timestamp that the worker picks up on its next tick, because a request
that fetches two public datasets and reloads two tables does not belong inside an HTTP handler.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from . import feedback, users
from .config import Settings
from .db import connect, parse_iso, utc_iso
from .notify import email as email_channel
from .notify import webpush as webpush_channel
from .security import generate_one_time_password
from .users import UserError
from .web import api_error, current_user, json_body, render, require_form_csrf

log = logging.getLogger("carhelper.admin")

router = APIRouter()

NO_STORE = {"Cache-Control": "no-store"}

# schema_meta keys owned by the ingest button (§7.7).
KEY_REQUESTED = "ingest_requested_at"
KEY_REQUESTED_BY = "ingest_requested_by"
KEY_LAST_AT = "ingest_last_at"
KEY_LAST_STATUS = "ingest_last_status"
KEY_LAST_ERROR = "ingest_last_error"
KEY_LAST_DETAIL = "ingest_last_detail"

EVENTS_ON_DASHBOARD = 20
EVENTS_ON_DATA_PAGE = 30


def _settings(request: Request) -> Settings:
    return request.app.state.settings


def _now() -> datetime:
    return datetime.now(UTC)


# --- small shared helpers for the templates -----------------------------------------


def age_label(hours: float) -> str:
    if hours < 1:
        return "mindre än en timme"
    if hours < 48:
        return f"{hours:.0f} timmar"
    return f"{hours / 24:.1f} dygn"


def report_json(report: Any) -> str:
    """A compact one-line summary of an IngestReport, for the events column."""
    try:
        payload = {
            "datasets": [
                {
                    "name": summary.name,
                    "loaded": summary.loaded,
                    "features": summary.feature_count,
                    "version": summary.load_version,
                }
                for summary in report.datasets
            ],
            "ms": report.duration_ms,
        }
    except AttributeError:  # pragma: no cover - defensive
        return str(report)
    return json.dumps(payload, ensure_ascii=False)


# --- meta helpers -------------------------------------------------------------------


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM schema_meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str | None) -> None:
    if value is None:
        conn.execute("DELETE FROM schema_meta WHERE key = ?", (key,))
        return
    conn.execute(
        "INSERT INTO schema_meta (key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


# --- the ingest queue ---------------------------------------------------------------


def request_ingest(conn: sqlite3.Connection, *, user_id: int | None, now: datetime) -> None:
    """Mark the datasets for a refresh. The worker does the work (§7.7, phase 7)."""
    set_meta(conn, KEY_REQUESTED, utc_iso(now))
    set_meta(conn, KEY_REQUESTED_BY, str(user_id) if user_id is not None else None)


def ingest_requested(conn: sqlite3.Connection) -> datetime | None:
    raw = get_meta(conn, KEY_REQUESTED)
    return parse_iso(raw) if raw else None


def record_ingest(
    conn: sqlite3.Connection,
    *,
    now: datetime,
    status: str,
    detail: str | None = None,
    error: str | None = None,
    car_id: int | None = None,
) -> None:
    """Store the outcome of one ingest and clear the request, in the caller's transaction."""
    set_meta(conn, KEY_REQUESTED, None)
    set_meta(conn, KEY_REQUESTED_BY, None)
    set_meta(conn, KEY_LAST_AT, utc_iso(now))
    set_meta(conn, KEY_LAST_STATUS, status)
    set_meta(conn, KEY_LAST_ERROR, (error or "")[:2000] or None)
    set_meta(conn, KEY_LAST_DETAIL, detail)
    conn.execute(
        "INSERT INTO events (at, user_id, car_id, parking_id, kind, detail)"
        " VALUES (?, NULL, ?, NULL, ?, ?)",
        (utc_iso(now), car_id, "ingest_ok" if status == "ok" else "ingest_failed", detail or error),
    )


# --- the dashboard ------------------------------------------------------------------


@dataclass(frozen=True)
class DatasetHealth:
    name: str
    source_url: str
    feature_count: int
    load_version: int
    fetched_at: str
    fetched_age_hours: float
    checked_age_hours: float
    sha256: str

    @property
    def is_stale(self) -> bool:
        return self.fetched_age_hours > 48


@dataclass(frozen=True)
class CarHealth:
    id: int
    name: str
    member_count: int
    open_since: str | None
    open_deadline: str | None


@dataclass(frozen=True)
class IngestState:
    requested_at: str | None
    last_at: str | None
    last_status: str | None
    last_error: str | None
    last_detail: str | None

    @property
    def queued(self) -> bool:
        return self.requested_at is not None


@dataclass(frozen=True)
class Dashboard:
    datasets: tuple[DatasetHealth, ...]
    cars: tuple[CarHealth, ...]
    events: tuple[sqlite3.Row, ...]
    ingest: IngestState
    db_bytes: int
    wal_bytes: int
    user_count: int
    admin_count: int
    feedback_open: int
    feedback_latest: tuple[feedback.Feedback, ...]
    push_ready: bool
    email_ready: bool
    uptime_seconds: float
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def db_megabytes(self) -> str:
        return f"{self.db_bytes / (1024 * 1024):.1f} MB"


def _file_bytes(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def dataset_health(conn: sqlite3.Connection, *, now: datetime) -> tuple[DatasetHealth, ...]:
    rows = conn.execute("SELECT * FROM dataset_meta ORDER BY dataset").fetchall()
    health = []
    for row in rows:
        fetched = parse_iso(row["fetched_at"])
        checked = parse_iso(row["checked_at"])
        health.append(
            DatasetHealth(
                name=row["dataset"],
                source_url=row["source_url"],
                feature_count=row["feature_count"],
                load_version=row["load_version"],
                fetched_at=row["fetched_at"],
                fetched_age_hours=(now - fetched).total_seconds() / 3600,
                checked_age_hours=(now - checked).total_seconds() / 3600,
                sha256=row["sha256"],
            )
        )
    return tuple(health)


def car_health(conn: sqlite3.Connection) -> tuple[CarHealth, ...]:
    rows = conn.execute(
        "SELECT c.id, c.name,"
        "  (SELECT COUNT(*) FROM car_members m WHERE m.car_id = c.id AND m.revoked_at IS NULL)"
        "    AS member_count,"
        "  (SELECT p.parked_at FROM parkings p WHERE p.car_id = c.id AND p.ended_at IS NULL"
        "    ORDER BY p.parked_at DESC LIMIT 1) AS open_since,"
        "  (SELECT p.deadline_at FROM parkings p WHERE p.car_id = c.id AND p.ended_at IS NULL"
        "    ORDER BY p.parked_at DESC LIMIT 1) AS open_deadline"
        " FROM cars c WHERE c.archived_at IS NULL ORDER BY c.name"
    ).fetchall()
    return tuple(
        CarHealth(
            id=row["id"],
            name=row["name"],
            member_count=int(row["member_count"]),
            open_since=row["open_since"],
            open_deadline=row["open_deadline"],
        )
        for row in rows
    )


def recent_events(conn: sqlite3.Connection, *, limit: int = EVENTS_ON_DASHBOARD) -> tuple[Any, ...]:
    return tuple(
        conn.execute(
            "SELECT e.*, u.display_name AS user_name, c.name AS car_name FROM events e"
            " LEFT JOIN users u ON u.id = e.user_id"
            " LEFT JOIN cars c ON c.id = e.car_id"
            " ORDER BY e.at DESC, e.id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    )


def ingest_state(conn: sqlite3.Connection) -> IngestState:
    return IngestState(
        requested_at=get_meta(conn, KEY_REQUESTED),
        last_at=get_meta(conn, KEY_LAST_AT),
        last_status=get_meta(conn, KEY_LAST_STATUS),
        last_error=get_meta(conn, KEY_LAST_ERROR),
        last_detail=get_meta(conn, KEY_LAST_DETAIL),
    )


def build_dashboard(
    conn: sqlite3.Connection, *, settings: Settings, now: datetime, uptime_seconds: float
) -> Dashboard:
    everyone = users.list_users(conn)
    return Dashboard(
        datasets=dataset_health(conn, now=now),
        cars=car_health(conn),
        events=recent_events(conn),
        ingest=ingest_state(conn),
        db_bytes=_file_bytes(settings.database_path),
        wal_bytes=_file_bytes(settings.database_path.with_suffix(".db-wal")),
        user_count=len(everyone),
        admin_count=sum(1 for one in everyone if one.is_admin and not one.is_disabled),
        feedback_open=feedback.open_count(conn),
        feedback_latest=tuple(feedback.latest_open(conn)),
        push_ready=webpush_channel.configured(settings),
        email_ready=email_channel.configured(settings),
        uptime_seconds=uptime_seconds,
    )


# --- admin pages --------------------------------------------------------------------


@router.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request) -> Any:
    user = current_user(request)
    settings = _settings(request)
    now = _now()
    started = float(getattr(request.app.state, "started_at", 0.0)) or 0.0
    uptime = max(0.0, datetime.now(UTC).timestamp() - started) if started else 0.0
    with closing(connect(settings)) as conn:
        dashboard = build_dashboard(conn, settings=settings, now=now, uptime_seconds=uptime)
    return render(
        request,
        "admin.html",
        user=user,
        dashboard=dashboard,
        now=now,
        tz=settings.tz,
        age_label=age_label,
    )


@router.get("/admin/anvandare", response_class=HTMLResponse)
async def admin_users_page(request: Request) -> Any:
    user = current_user(request)
    with closing(connect(_settings(request))) as conn:
        everyone = users.list_users(conn)
    return render(request, "admin_users.html", user=user, users=everyone)


@router.get("/admin/data", response_class=HTMLResponse)
async def admin_data_page(request: Request, uppdaterad: str | None = None) -> Any:
    user = current_user(request)
    settings = _settings(request)
    now = _now()
    with closing(connect(settings)) as conn:
        dashboard = build_dashboard(conn, settings=settings, now=now, uptime_seconds=0.0)
        events = recent_events(conn, limit=EVENTS_ON_DATA_PAGE)
    return render(
        request,
        "admin_data.html",
        user=user,
        dashboard=dashboard,
        events=events,
        queued=uppdaterad == "1",
        now=now,
        tz=settings.tz,
        age_label=age_label,
    )


@router.post("/admin/data")
async def admin_data_refresh(request: Request) -> Any:
    user = current_user(request)
    form = await request.form()
    require_form_csrf(request, form.get("csrf_token"))
    with closing(connect(_settings(request))) as conn:
        request_ingest(conn, user_id=user.id, now=_now())
    log.info("ingest requested by %s", user.username)
    return RedirectResponse("/admin/data?uppdaterad=1", status_code=303)


@router.get("/admin/feedback", response_class=HTMLResponse)
async def admin_feedback_page(request: Request, los: str | None = None) -> Any:
    user = current_user(request)
    with closing(connect(_settings(request))) as conn:
        items = feedback.list_all(conn)
    return render(
        request,
        "admin_feedback.html",
        user=user,
        items=items,
        resolved=str(los or ""),
    )


@router.post("/admin/feedback/{feedback_id}")
async def admin_feedback_resolve(request: Request, feedback_id: int) -> Any:
    user = current_user(request)
    form = await request.form()
    require_form_csrf(request, form.get("csrf_token"))
    resolved = form.get("resolved") not in {"0", "false", "off"}
    with closing(connect(_settings(request))) as conn:
        try:
            feedback.resolve(conn, feedback_id, now=_now(), resolved=resolved)
        except feedback.FeedbackError:
            return render(
                request,
                "admin_feedback.html",
                user=user,
                items=feedback.list_all(conn),
                error="Feedbacken finns inte.",
                status_code=404,
            )
    return RedirectResponse(f"/admin/feedback?los={'1' if resolved else '0'}", status_code=303)


# --- admin JSON (§10) ---------------------------------------------------------------


def _user_json(user: Any) -> dict[str, Any]:
    return {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "is_admin": user.is_admin,
        "must_change_password": user.must_change_password,
        "email": user.email,
        "disabled": user.is_disabled,
    }


def _user_error(exc: UserError) -> JSONResponse:
    status = 409 if isinstance(exc, (users.UsernameTaken, users.LastAdmin)) else 400
    return api_error("invalid_user", str(exc), status)


@router.post("/api/admin/users", status_code=201)
async def create_user(request: Request) -> Any:
    data = await json_body(request)
    admin = current_user(request)
    now = _now()
    password = generate_one_time_password()

    with closing(connect(_settings(request))) as conn:
        try:
            user = users.create_user(
                conn,
                username=str(data.get("username") or ""),
                display_name=str(data.get("display_name") or ""),
                password=password,
                now=now,
                is_admin=bool(data.get("is_admin")),
                email=str(data.get("email") or "") or None,
                created_by=admin.id,
                must_change_password=True,
            )
        except UserError as exc:
            return _user_error(exc)

    payload = {**_user_json(user), "one_time_password": password}
    return JSONResponse(payload, status_code=201, headers=NO_STORE)


@router.post("/api/admin/users/{user_id}/reset")
async def reset_user_password(user_id: int, request: Request) -> Any:
    with closing(connect(_settings(request))) as conn:
        if users.get(conn, user_id) is None:
            return api_error("not_found", "Användaren finns inte.", 404)
        password = users.reset_password(conn, user_id, now=_now())
        updated = users.get(conn, user_id)
    assert updated is not None
    return JSONResponse(
        {"user": _user_json(updated), "one_time_password": password},
        status_code=200,
        headers=NO_STORE,
    )


@router.post("/api/admin/users/{user_id}/disable")
async def disable_user(user_id: int, request: Request) -> Any:
    data = await json_body(request)
    admin = current_user(request)
    disabled = bool(data.get("disabled"))
    if disabled and user_id == admin.id:
        return api_error("not_allowed", "Du kan inte stänga av dig själv.", 409)

    with closing(connect(_settings(request))) as conn:
        try:
            user = users.set_disabled(conn, user_id, disabled, now=_now())
        except users.UnknownUser as exc:
            return api_error("not_found", str(exc), 404)
        except UserError as exc:
            return _user_error(exc)
    return JSONResponse({"user": _user_json(user)}, status_code=200)


@router.post("/api/admin/users/{user_id}/admin")
async def toggle_user_admin(user_id: int, request: Request) -> Any:
    data = await json_body(request)
    admin = current_user(request)
    is_admin = bool(data.get("is_admin"))
    if not is_admin and user_id == admin.id:
        return api_error("not_allowed", "Du kan inte ta bort din egen adminroll.", 409)

    with closing(connect(_settings(request))) as conn:
        try:
            user = users.set_admin(conn, user_id, is_admin)
        except users.UnknownUser as exc:
            return api_error("not_found", str(exc), 404)
        except UserError as exc:
            return _user_error(exc)
    return JSONResponse({"user": _user_json(user)}, status_code=200)


@router.post("/api/admin/ingest", status_code=202)
async def start_ingest(request: Request) -> Any:
    """Queue a refresh; the worker performs it on its next tick (§7.7)."""
    user = current_user(request)
    with closing(connect(_settings(request))) as conn:
        request_ingest(conn, user_id=user.id, now=_now())
        state = ingest_state(conn)
        cars_open = len([one for one in car_health(conn) if one.open_since])
    log.info("ingest queued by %s", user.username)
    return JSONResponse(
        {
            "queued": True,
            "requested_at": state.requested_at,
            "open_parkings": cars_open,
            "detail": "Kön behandlas av arbetaren inom en minut.",
        },
        status_code=202,
    )


@router.post("/api/admin/feedback/{feedback_id}/resolve")
async def resolve_feedback(feedback_id: int, request: Request) -> Any:
    body = await request.body()
    resolved = True
    if body:
        data = await json_body(request)
        resolved = bool(data.get("resolved", True))
    with closing(connect(_settings(request))) as conn:
        try:
            item = feedback.resolve(conn, feedback_id, now=_now(), resolved=resolved)
        except feedback.FeedbackError as exc:
            return api_error("not_found", str(exc), 404)
    return JSONResponse({"id": item.id, "resolved_at": item.resolved_at}, status_code=200)


__all__ = [
    "Dashboard",
    "build_dashboard",
    "car_health",
    "dataset_health",
    "get_meta",
    "ingest_requested",
    "ingest_state",
    "record_ingest",
    "request_ingest",
    "router",
    "set_meta",
]
