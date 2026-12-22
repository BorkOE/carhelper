"""HTTP plumbing shared by the app factory and the routers.

One place decides what is public, what needs a session and what needs an admin, so the
guard middleware and the tests that police it cannot drift apart. Prefix lists are data:
`tests/test_auth.py::test_every_route_is_classified` walks the real route table and fails
when a new route belongs to none of them, which is what stops a phase from quietly adding
an unprotected page.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__, cars
from .security import csrf_matches
from .users import User

# Reachable without a session. `/` is public because it only decides where to send you.
# `/sw.js` and `/manifest.webmanifest` are public because both must be served from the
# root (a service worker's scope and a manifest's scope are their directories) and neither
# contains data — only the push plumbing and the app's name and icons.
PUBLIC_PATHS = frozenset({"/", "/login", "/healthz", "/sw.js", "/manifest.webmanifest"})
PUBLIC_PREFIXES = (
    "/static/",
    # Public share links: the map page and the public parking layer under /api/share/.
    # The guard checks is_public before is_protected, so these stay reachable without a
    # session even though "/api/" is a protected prefix.
    "/share/",
    "/api/share/",
)

# Anything else that exists as a route must start with one of these. Adding a screen in a
# later phase means adding its prefix here (and the classification test will say so).
PROTECTED_PREFIXES = (
    "/app",
    "/bilar",
    "/inbjudan",
    "/historik",
    "/installningar",
    "/feedback",
    "/byt-losenord",
    "/logga-ut",
    "/api/",
)
ADMIN_PREFIXES = ("/admin", "/api/admin/")

# A user who must change their password may still reach these.
USABLE_WHILE_FORCED = ("/byt-losenord", "/logga-ut")


def is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


def is_protected(path: str) -> bool:
    return not is_public(path) and (
        path.startswith(PROTECTED_PREFIXES) or path.startswith(ADMIN_PREFIXES)
    )


def is_admin_only(path: str) -> bool:
    return path.startswith(ADMIN_PREFIXES)


def wants_json(request: Request) -> bool:
    return request.url.path.startswith("/api/") or "application/json" in request.headers.get(
        "accept", ""
    )


def api_error(code: str, message: str, status: int) -> JSONResponse:
    """The one error envelope from §10: ``{"error": {"code", "message"}}``, message Swedish."""
    return JSONResponse(
        {"error": {"code": code, "message": message}},
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


def render(
    request: Request,
    name: str,
    *,
    status_code: int = 200,
    **context: Any,
) -> HTMLResponse:
    """Render a template with the values every page needs (user, CSRF token, version)."""
    context.setdefault("user", getattr(request.state, "user", None))
    context.setdefault("csrf_token", getattr(request.state, "csrf_token", ""))
    context.setdefault("version", __version__)
    context.setdefault("asset_version", getattr(request.app.state, "asset_version", ""))
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name=name,
        context=context,
        status_code=status_code,
        # HTML must never be served stale: a cached page pointing at the previous bundle is
        # half the "old and new at the same time" problem.
        headers={"Cache-Control": "no-cache"},
    )


def current_user(request: Request) -> User:
    """The logged-in user, or a 401. The middleware has already done the real check."""
    user: User | None = getattr(request.state, "user", None)
    if user is None:  # pragma: no cover - defence in depth; the guard runs first
        raise StarletteHTTPException(status_code=401, detail="Du är inte inloggad.")
    return user


def current_user_id(request: Request) -> int:
    return current_user(request).id


STALE_FORM_ERROR = "Sidan har gått ut. Ladda om och försök igen."
UNKNOWN_CAR_ERROR = "Bilen finns inte."


def require_form_csrf(request: Request, submitted: Any) -> None:
    """Form posts cannot be read by middleware, so each handler checks its own body."""
    if not csrf_matches(str(submitted or ""), getattr(request.state, "csrf_token", None)):
        raise StarletteHTTPException(status_code=403, detail=STALE_FORM_ERROR)


async def json_body(request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise StarletteHTTPException(status_code=400, detail="Ogiltig förfrågan.") from exc
    if not isinstance(data, dict):
        raise StarletteHTTPException(status_code=400, detail="Ogiltig förfrågan.")
    return data


# --- car authorisation (invariant 20) ------------------------------------------------


def car_for_member(conn: sqlite3.Connection, car_id: int, user: User) -> cars.Car:
    """A car this user belongs to, or a 404.

    404 and not 403: a non-member must not learn that a car id exists (§10's matrix).
    An admin without membership is treated the same way here — management routes use
    :func:`car_for_owner`, which lets admins through.
    """
    car = cars.get(conn, car_id)
    if car is None or cars.role_of(conn, car_id, user.id) is None:
        raise StarletteHTTPException(status_code=404, detail=UNKNOWN_CAR_ERROR)
    return car


def car_for_owner(conn: sqlite3.Connection, car_id: int, user: User) -> cars.Car:
    """A car this user owns (or that an admin manages): 404 for strangers, 403 for members."""
    car = cars.get(conn, car_id)
    if car is None:
        raise StarletteHTTPException(status_code=404, detail=UNKNOWN_CAR_ERROR)
    role = cars.role_of(conn, car_id, user.id)
    if role is None and not user.is_admin:
        raise StarletteHTTPException(status_code=404, detail=UNKNOWN_CAR_ERROR)
    if role != cars.ROLE_OWNER and not user.is_admin:
        raise StarletteHTTPException(
            status_code=403, detail="Bara ägaren kan ändra bilen och dess medlemmar."
        )
    return car


def connect_for(request: Request) -> sqlite3.Connection:
    """A connection for middleware, which has no access to the ``get_db`` dependency."""
    from .db import connect  # local import keeps the module import graph obvious

    return connect(request.app.state.settings)


__all__ = [
    "ADMIN_PREFIXES",
    "PROTECTED_PREFIXES",
    "PUBLIC_PATHS",
    "PUBLIC_PREFIXES",
    "STALE_FORM_ERROR",
    "UNKNOWN_CAR_ERROR",
    "USABLE_WHILE_FORCED",
    "api_error",
    "car_for_member",
    "car_for_owner",
    "connect_for",
    "current_user",
    "current_user_id",
    "is_admin_only",
    "is_protected",
    "is_public",
    "json_body",
    "render",
    "require_form_csrf",
    "wants_json",
]
