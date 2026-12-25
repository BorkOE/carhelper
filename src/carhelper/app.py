"""The FastAPI application: factory, logging, request ids, auth guard, error rendering.

Boot order matters: ``create_app`` is the only construction path (D14), the database is
created from ``schema.sql`` in the lifespan, and the auth middleware sits inside the
request-context middleware so even a rejected request is logged with its request id.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import sqlite3
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Match

from . import __version__, account, admin, auth, garage, worker
from .config import Settings
from .db import connect, init_db
from .security import (
    CSRF_COOKIE,
    SAFE_METHODS,
    SESSION_COOKIE,
    csrf_matches,
    load_session,
    new_csrf_token,
    purge_expired_sessions,
)
from .users import User
from .web import api_error, is_admin_only, is_protected, render, wants_json

PACKAGE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = PACKAGE_DIR / "templates"
STATIC_DIR = PACKAGE_DIR / "static"

log = logging.getLogger("carhelper")

# Swedish defaults for the statuses the framework raises on its own (§7.8: error pages are
# part of the product, and "Not Found" is not Swedish).
STATUS_TEXT = {
    400: "Förfrågan gick inte att läsa.",
    403: "Du har inte behörighet hit.",
    404: "Sidan finns inte.",
    405: "Den här sidan tar inte emot den sortens förfrågan.",
    410: "Länken har gått ut.",
    422: "Något i förfrågan stämmer inte.",
    429: "För många förfrågningar — vänta en stund.",
    500: "Något gick fel på servern.",
}
STATUS_HINTS = {
    404: "Kanske ligger den under en annan bil, eller så har den flyttats.",
    403: "Be ägaren om åtkomst om du ska komma åt den här bilen.",
    409: "Ladda om sidan och försök igen.",
    410: "Skapa en ny inbjudan från bilsidan.",
}

CSRF_MAX_AGE = 30 * 24 * 3600


def static_version(directory: Path) -> str:
    """A short hash of the CSS/JS bundle, appended to every asset URL.

    Cache busting that does not depend on a human bumping a number: change any file and
    every asset URL changes with it. This is what stops a phone holding an old ``map.js``
    next to a new ``app.js`` — a mismatch that silently disables the map controls.
    """
    digest = hashlib.sha256()
    for path in sorted(directory.rglob("*")):
        if path.is_file() and path.suffix in {".js", ".css"}:
            digest.update(path.name.encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()[:10]


def dataset_age_hours(settings: Settings) -> float | None:
    """Hours since the geodata source was last polled; ``None`` when nothing is loaded yet."""
    try:
        conn = connect(settings)
    except sqlite3.Error:  # pragma: no cover - unreadable database is a 500 elsewhere
        return None
    try:
        row = conn.execute("SELECT MAX(checked_at) AS ts FROM dataset_meta").fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if row is None or not row["ts"]:
        return None
    try:
        fetched = datetime.fromisoformat(row["ts"])
    except ValueError:
        return None
    if fetched.tzinfo is None:
        fetched = fetched.replace(tzinfo=UTC)
    hours = (datetime.now(UTC) - fetched).total_seconds() / 3600
    return round(hours, 1)


def _route_exists(app: FastAPI, scope: dict) -> bool:
    """True when some registered route matches this path (method aside).

    Cheap enough at this size (a couple of dozen routes) and it keeps the guard from
    answering 401 to a URL that does not exist.
    """
    return any(route.matches(scope)[0] is not Match.NONE for route in app.router.routes)


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=level.upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        force=False,
    )
    logging.getLogger("carhelper").setLevel(level.upper())


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the app. Tests pass Settings explicitly; production uses the environment."""
    resolved = settings or Settings.load()
    configure_logging(resolved.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        resolved.ensure_dirs()
        init_db(resolved)
        with closing(connect(resolved)) as conn:
            removed = purge_expired_sessions(conn, now=datetime.now(UTC))
        app.state.started_at = time.time()
        log.info(
            "starting carhelper %s (db=%s, tz=%s, worker=%s, expired_sessions=%s)",
            __version__,
            resolved.database_path,
            resolved.timezone,
            "on" if resolved.worker_enabled else "off",
            removed,
        )
        worker_task = (
            asyncio.create_task(worker.run_forever(resolved)) if resolved.worker_enabled else None
        )
        try:
            yield
        finally:
            if worker_task is not None:
                worker_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await worker_task
            log.info("stopping carhelper %s", __version__)

    app = FastAPI(
        title="Vart fan är bilen?!",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = resolved
    app.state.asset_version = static_version(STATIC_DIR)
    app.state.started_at = time.time()
    app.state.templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def authentication(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        """Load the session, bootstrap the CSRF cookie, then guard (§10's matrix).

        Registered *before* ``request_context`` so the latter wraps it: a 401 or a redirect
        still gets a request id and a log line.

        The guard only fires for paths that exist as routes, so an unknown ``/api/…`` is a
        JSON 404 rather than a 401 (which would be a lie and would hide typos).
        """
        path = request.url.path
        request.state.user = None
        request.state.session_token = request.cookies.get(SESSION_COOKIE)
        csrf_token = request.cookies.get(CSRF_COOKIE) or new_csrf_token()
        request.state.csrf_token = csrf_token

        if request.state.session_token and not path.startswith("/static/"):
            with closing(connect(resolved)) as conn:
                row = load_session(conn, request.state.session_token, now=datetime.now(UTC))
            if row is not None:
                request.state.user = User.from_row(row)

        user: User | None = request.state.user
        is_api = path.startswith("/api/")

        if is_protected(path) and _route_exists(app, request.scope):
            if user is None:
                if is_api:
                    return api_error("unauthenticated", "Du är inte inloggad.", 401)
                # 302, not 303: a *guard* redirect (the request was never processed), which
                # is what §10's matrix documents. 303 is reserved for "your POST worked,
                # GET this instead".
                return RedirectResponse(f"/login?next={quote(path)}", status_code=302)
            if is_admin_only(path) and not user.is_admin:
                if is_api:
                    return api_error("forbidden", "Du har inte behörighet till det här.", 403)
                return render(
                    request,
                    "error.html",
                    status=403,
                    message="Du har inte behörighet till den här sidan.",
                    status_code=403,
                )
            if user.must_change_password and not path.startswith(("/byt-losenord", "/logga-ut")):
                if is_api:
                    return api_error(
                        "password_change_required", "Byt lösenord innan du fortsätter.", 403
                    )
                return RedirectResponse("/byt-losenord", status_code=303)

            # Every state-changing API call carries the token in a header (double submit);
            # form posts check it inside their handler, where the body is still readable.
            # After the session check, so an anonymous caller learns 401 and not 403.
            if (
                is_api
                and request.method not in SAFE_METHODS
                and not csrf_matches(request.headers.get("X-CSRF-Token"), csrf_token)
            ):
                return api_error(
                    "csrf_failed",
                    "Ogiltig eller utgången CSRF-token. Ladda om sidan och försök igen.",
                    403,
                )

        response = await call_next(request)
        if CSRF_COOKIE not in request.cookies:
            response.set_cookie(
                CSRF_COOKIE,
                csrf_token,
                max_age=CSRF_MAX_AGE,
                httponly=True,
                secure=resolved.cookie_secure,
                samesite="lax",
                path="/",
            )
        return response

    @app.middleware("http")
    async def request_context(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request_id = uuid.uuid4().hex[:12]
        request.state.request_id = request_id
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            elapsed_ms = (time.perf_counter() - started) * 1000
            log.exception(
                "%s %s failed after %.0f ms id=%s",
                request.method,
                request.url.path,
                elapsed_ms,
                request_id,
            )
            raise
        elapsed_ms = (time.perf_counter() - started) * 1000
        response.headers["X-Request-ID"] = request_id
        log.info(
            "%s %s -> %s in %.0f ms id=%s",
            request.method,
            request.url.path,
            response.status_code,
            elapsed_ms,
            request_id,
        )
        return response

    # Register for Starlette's HTTPException, not FastAPI's subclass: routing misses raise
    # the base class, so a handler keyed on the subclass would never run (and the default
    # {"detail": …} body would leak through).
    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(request: Request, exc: StarletteHTTPException) -> Response:
        detail = exc.detail if isinstance(exc.detail, str) else ""
        if not detail or detail == "Not Found":
            detail = STATUS_TEXT.get(exc.status_code, "Något gick fel.")
        if wants_json(request):
            return JSONResponse(
                {"error": {"code": str(exc.status_code), "message": detail}},
                status_code=exc.status_code,
                headers=exc.headers,
            )
        return render(
            request,
            "error.html",
            status=exc.status_code,
            message=detail,
            hint=STATUS_HINTS.get(exc.status_code),
            status_code=exc.status_code,
        )

    @app.exception_handler(Exception)
    async def handle_unexpected(request: Request, exc: Exception) -> Response:
        request_id = getattr(request.state, "request_id", "-")
        log.exception("unhandled error id=%s on %s", request_id, request.url.path)
        message = f"Internt fel. Referens: {request_id}"
        if wants_json(request):
            return JSONResponse(
                {"error": {"code": "internal_error", "message": message}}, status_code=500
            )
        return render(request, "error.html", status=500, message=message, status_code=500)

    app.include_router(account.router)
    app.include_router(admin.router)
    app.include_router(auth.router)
    app.include_router(garage.router)

    @app.get("/manifest.webmanifest", include_in_schema=False)
    async def webmanifest() -> Response:
        """Served from the root so the manifest's scope is "/" — from /static/ it would be
        /static/, and a start_url outside the scope is ignored by the browser."""
        return FileResponse(
            STATIC_DIR / "manifest.webmanifest",
            media_type="application/manifest+json",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/sw.js", include_in_schema=False)
    async def service_worker() -> Response:
        """The service worker has to live at the root: its scope is its directory."""
        return FileResponse(
            STATIC_DIR / "sw.js",
            media_type="text/javascript",
            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
        )

    @app.get("/healthz", include_in_schema=False)
    async def healthz(request: Request) -> dict[str, object]:
        started = getattr(request.app.state, "started_at", time.time())
        return {
            "ok": True,
            "version": __version__,
            "dataset_age_hours": dataset_age_hours(resolved),
            "uptime_seconds": int(time.time() - started),
        }

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def index(request: Request) -> Response:
        """§7.1: the root only decides where to send you."""
        destination = "/app" if getattr(request.state, "user", None) else "/login"
        return RedirectResponse(destination, status_code=302)

    return app
