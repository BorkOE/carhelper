"""Auth, account and admin routes (PLAN.md §12 phase 3, screens in §7.1/§7.2).

Two shapes of caller live here:

* **HTML forms** — login, logout and the password change; each one verifies the CSRF token
  out of the form body itself, because the body cannot be re-read by middleware;
* **JSON** — ``/api/admin/users*`` and ``/api/password``; the middleware has already
  checked the ``X-CSRF-Token`` header and the session, so these handlers only do work.

Every failure the user can cause comes back as Swedish text: a sentence on a page, or
``{"error": {"code", "message"}}`` for JSON (§10).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import users
from .config import Settings
from .db import connect
from .security import (
    SESSION_COOKIE,
    Session,
    create_session,
    revoke_session,
    revoke_user_sessions,
)
from .users import LoginStatus
from .web import api_error, current_user, json_body, render, require_form_csrf

log = logging.getLogger("carhelper.auth")

router = APIRouter()

VAGUE_LOGIN_ERROR = "Fel användarnamn eller lösenord"
LOCKOUT_ERROR = "För många försök, vänta en stund"
STALE_FORM_ERROR = "Sidan har gått ut. Ladda om och försök igen."

NO_STORE = {"Cache-Control": "no-store"}


# --- helpers ------------------------------------------------------------------------


def _settings(request: Request) -> Settings:
    return request.app.state.settings


def _now() -> datetime:
    return datetime.now(UTC)


def _client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _safe_next(value: str | None) -> str:
    """Only same-site absolute paths survive; ``//evil.example`` is an open redirect."""
    candidate = (value or "").strip()
    if candidate.startswith("/") and not candidate.startswith(("//", "/\\")):
        return candidate
    return ""


async def _form(request: Request) -> Any:
    try:
        return await request.form()
    except (ValueError, RuntimeError) as exc:  # pragma: no cover - malformed body
        raise StarletteHTTPException(status_code=400, detail="Ogiltig förfrågan.") from exc


def _set_session_cookie(response: Response, session: Session, settings: Settings) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        session.token,
        max_age=settings.session_ttl_days * 24 * 3600,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/",
    )


# --- login and logout ---------------------------------------------------------------


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, next: str = "") -> Any:
    target = _safe_next(next)
    if getattr(request.state, "user", None) is not None:
        return RedirectResponse(target or "/app", status_code=303)
    return render(request, "login.html", next=target, error=None, username="")


@router.post("/login")
async def login_submit(request: Request) -> Any:
    settings = _settings(request)
    form = await _form(request)
    require_form_csrf(request, form.get("csrf_token"))

    username = str(form.get("username") or "").strip()
    password = str(form.get("password") or "")
    target = _safe_next(str(form.get("next") or ""))
    now = _now()

    conn = connect(settings)
    try:
        result = users.authenticate(
            conn,
            username=username,
            password=password,
            now=now,
            ip=_client_ip(request),
            max_attempts=settings.login_max_attempts,
            window_minutes=settings.login_lockout_minutes,
        )
        if result.status is LoginStatus.LOCKED:
            return render(
                request,
                "login.html",
                error=LOCKOUT_ERROR,
                username=username,
                next=target,
                status_code=429,
            )
        if result.status is not LoginStatus.OK or result.user_id is None:
            return render(
                request,
                "login.html",
                error=VAGUE_LOGIN_ERROR,
                username=username,
                next=target,
                status_code=401,
            )
        user = users.get(conn, result.user_id)
        assert user is not None  # authenticated a moment ago
        session = create_session(
            conn,
            user.id,
            now=now,
            ttl_days=settings.session_ttl_days,
            user_agent=request.headers.get("user-agent"),
            ip=_client_ip(request),
        )
    finally:
        conn.close()

    destination = "/byt-losenord" if user.must_change_password else (target or "/app")
    log.info("login ok: %s", user.username)
    response = RedirectResponse(destination, status_code=303)
    _set_session_cookie(response, session, settings)
    return response


@router.post("/logga-ut")
async def logout(request: Request) -> Any:
    form = await _form(request)
    require_form_csrf(request, form.get("csrf_token"))
    conn = connect(_settings(request))
    try:
        revoke_session(conn, getattr(request.state, "session_token", None))
    finally:
        conn.close()
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


# --- the authenticated shell --------------------------------------------------------


@router.get("/byt-losenord")
async def password_page(request: Request) -> Any:
    user = current_user(request)
    return render(request, "password.html", user=user, forced=user.must_change_password)


@router.post("/byt-losenord")
async def password_submit(request: Request) -> Any:
    settings = _settings(request)
    user = current_user(request)
    form = await _form(request)
    require_form_csrf(request, form.get("csrf_token"))

    current = str(form.get("current") or "")
    new = str(form.get("new") or "")
    repeated = str(form.get("repeat") or "")
    now = _now()

    def failed(message: str, status: int = 400) -> Any:
        return render(
            request,
            "password.html",
            user=user,
            forced=user.must_change_password,
            error=message,
            status_code=status,
        )

    if new != repeated:
        return failed("De nya lösenorden är inte lika.")

    conn = connect(settings)
    try:
        users.change_own_password(conn, user=user, current=current, new=new, now=now)
        # A password change is a privilege change: every other session of this user dies,
        # and this one gets a fresh token so a stolen cookie does not survive either.
        revoke_user_sessions(conn, user.id)
        session = create_session(
            conn,
            user.id,
            now=now,
            ttl_days=settings.session_ttl_days,
            user_agent=request.headers.get("user-agent"),
            ip=_client_ip(request),
        )
    except users.WeakPassword as exc:
        return failed(str(exc))
    finally:
        conn.close()

    response = RedirectResponse("/app", status_code=303)
    _set_session_cookie(response, session, settings)
    return response


# --- own account (§10: POST /api/password) ------------------------------------------


@router.post("/api/password")
async def change_password_api(request: Request) -> Any:
    data = await json_body(request)
    user = current_user(request)
    now = _now()

    conn = connect(_settings(request))
    try:
        users.change_own_password(
            conn,
            user=user,
            current=str(data.get("current") or ""),
            new=str(data.get("new") or ""),
            now=now,
        )
        revoke_user_sessions(
            conn, user.id, keep_token=getattr(request.state, "session_token", None)
        )
    except users.WeakPassword as exc:
        return api_error("weak_password", str(exc), 400)
    finally:
        conn.close()
    log.info("password changed via API for %s", user.username)
    return Response(status_code=204, headers=NO_STORE)


__all__ = ["router"]
