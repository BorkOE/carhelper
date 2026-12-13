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

import json
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import users
from .config import Settings
from .db import connect
from .security import (
    SESSION_COOKIE,
    Session,
    create_session,
    csrf_matches,
    generate_one_time_password,
    revoke_session,
    revoke_user_sessions,
)
from .users import LoginStatus, User, UserError
from .web import api_error, current_user, render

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


def _require_form_csrf(request: Request, submitted: Any) -> None:
    if not csrf_matches(str(submitted or ""), getattr(request.state, "csrf_token", None)):
        raise StarletteHTTPException(status_code=403, detail=STALE_FORM_ERROR)


async def _json_body(request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise StarletteHTTPException(status_code=400, detail="Ogiltig förfrågan.") from exc
    if not isinstance(data, dict):
        raise StarletteHTTPException(status_code=400, detail="Ogiltig förfrågan.")
    return data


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


def _user_json(user: User) -> dict[str, Any]:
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
    _require_form_csrf(request, form.get("csrf_token"))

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
    _require_form_csrf(request, form.get("csrf_token"))
    conn = connect(_settings(request))
    try:
        revoke_session(conn, getattr(request.state, "session_token", None))
    finally:
        conn.close()
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


# --- the authenticated shell --------------------------------------------------------


@router.get("/app")
async def app_page(request: Request) -> Any:
    return render(request, "app.html", user=current_user(request))


@router.get("/byt-losenord")
async def password_page(request: Request) -> Any:
    user = current_user(request)
    return render(request, "password.html", user=user, forced=user.must_change_password)


@router.post("/byt-losenord")
async def password_submit(request: Request) -> Any:
    settings = _settings(request)
    user = current_user(request)
    form = await _form(request)
    _require_form_csrf(request, form.get("csrf_token"))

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


# --- admin pages --------------------------------------------------------------------


@router.get("/admin")
async def admin_page(request: Request) -> Any:
    user = current_user(request)
    conn = connect(_settings(request))
    try:
        everyone = users.list_users(conn)
    finally:
        conn.close()
    return render(
        request,
        "admin.html",
        user=user,
        admin_count=sum(1 for one in everyone if one.is_admin and not one.is_disabled),
        user_count=len(everyone),
    )


@router.get("/admin/anvandare")
async def admin_users_page(request: Request) -> Any:
    user = current_user(request)
    conn = connect(_settings(request))
    try:
        everyone = users.list_users(conn)
    finally:
        conn.close()
    return render(request, "admin_users.html", user=user, users=everyone)


# --- admin API (§10) ----------------------------------------------------------------


@router.post("/api/admin/users", status_code=201)
async def create_user(request: Request) -> Any:
    data = await _json_body(request)
    admin = current_user(request)
    now = _now()
    password = generate_one_time_password()

    conn = connect(_settings(request))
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
    finally:
        conn.close()

    payload = {**_user_json(user), "one_time_password": password}
    return JSONResponse(payload, status_code=201, headers=NO_STORE)


@router.post("/api/admin/users/{user_id}/reset")
async def reset_user_password(user_id: int, request: Request) -> Any:
    conn = connect(_settings(request))
    try:
        if users.get(conn, user_id) is None:
            return api_error("not_found", "Användaren finns inte.", 404)
        password = users.reset_password(conn, user_id, now=_now())
        updated = users.get(conn, user_id)
    finally:
        conn.close()
    assert updated is not None
    return JSONResponse(
        {"user": _user_json(updated), "one_time_password": password},
        status_code=200,
        headers=NO_STORE,
    )


@router.post("/api/admin/users/{user_id}/disable")
async def disable_user(user_id: int, request: Request) -> Any:
    data = await _json_body(request)
    admin = current_user(request)
    disabled = bool(data.get("disabled"))
    if disabled and user_id == admin.id:
        return api_error("not_allowed", "Du kan inte stänga av dig själv.", 409)

    conn = connect(_settings(request))
    try:
        user = users.set_disabled(conn, user_id, disabled, now=_now())
    except users.UnknownUser as exc:
        return api_error("not_found", str(exc), 404)
    except UserError as exc:
        return _user_error(exc)
    finally:
        conn.close()
    return JSONResponse({"user": _user_json(user)}, status_code=200)


@router.post("/api/admin/users/{user_id}/admin")
async def toggle_user_admin(user_id: int, request: Request) -> Any:
    data = await _json_body(request)
    admin = current_user(request)
    is_admin = bool(data.get("is_admin"))
    if not is_admin and user_id == admin.id:
        return api_error("not_allowed", "Du kan inte ta bort din egen adminroll.", 409)

    conn = connect(_settings(request))
    try:
        user = users.set_admin(conn, user_id, is_admin)
    except users.UnknownUser as exc:
        return api_error("not_found", str(exc), 404)
    except UserError as exc:
        return _user_error(exc)
    finally:
        conn.close()
    return JSONResponse({"user": _user_json(user)}, status_code=200)


# --- own account (§10: POST /api/password) ------------------------------------------


@router.post("/api/password")
async def change_password_api(request: Request) -> Any:
    data = await _json_body(request)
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
