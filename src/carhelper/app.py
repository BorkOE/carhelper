"""The FastAPI application: factory, logging, request ids, error rendering, /healthz."""

from __future__ import annotations

import logging
import sqlite3
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .config import Settings
from .db import connect, init_db

PACKAGE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = PACKAGE_DIR / "templates"
STATIC_DIR = PACKAGE_DIR / "static"

log = logging.getLogger("carhelper")


def dataset_age_hours(settings: Settings) -> float | None:
    """Hours since the newest geodata was loaded; ``None`` when nothing is loaded yet."""
    try:
        conn = connect(settings)
    except sqlite3.Error:  # pragma: no cover - unreadable database is a 500 elsewhere
        return None
    try:
        row = conn.execute("SELECT MAX(fetched_at) AS ts FROM dataset_meta").fetchone()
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
        app.state.started_at = time.time()
        log.info(
            "starting carhelper %s (db=%s, tz=%s, worker=%s)",
            __version__,
            resolved.database_path,
            resolved.timezone,
            "on" if resolved.worker_enabled else "off",
        )
        try:
            yield
        finally:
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
    app.state.started_at = time.time()
    app.state.templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    templates: Jinja2Templates = app.state.templates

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

    def _wants_json(request: Request) -> bool:
        return request.url.path.startswith("/api/") or "application/json" in request.headers.get(
            "accept", ""
        )

    # Register for Starlette's HTTPException, not FastAPI's subclass: routing misses raise
    # the base class, so a handler keyed on the subclass would never run (and the default
    # {"detail": …} body would leak through).
    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(request: Request, exc: StarletteHTTPException) -> Response:
        detail = exc.detail if isinstance(exc.detail, str) else "Något gick fel"
        if _wants_json(request):
            return JSONResponse(
                {"error": {"code": str(exc.status_code), "message": detail}},
                status_code=exc.status_code,
                headers=exc.headers,
            )
        return templates.TemplateResponse(
            request=request,
            name="error.html",
            context={"status": exc.status_code, "message": detail},
            status_code=exc.status_code,
        )

    @app.exception_handler(Exception)
    async def handle_unexpected(request: Request, exc: Exception) -> Response:
        request_id = getattr(request.state, "request_id", "-")
        log.exception("unhandled error id=%s on %s", request_id, request.url.path)
        if _wants_json(request):
            return JSONResponse(
                {
                    "error": {
                        "code": "internal_error",
                        "message": f"Internt fel. Referens: {request_id}",
                    }
                },
                status_code=500,
            )
        return templates.TemplateResponse(
            request=request,
            name="error.html",
            context={
                "status": 500,
                "message": f"Internt fel. Referens: {request_id}",
            },
            status_code=500,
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

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={"version": __version__},
        )

    return app
