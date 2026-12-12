# syntax=docker/dockerfile:1

# uv binary, pinned to the version used in development (see `uv --version`).
FROM ghcr.io/astral-sh/uv:0.13.12 AS uv

FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

COPY --from=uv /uv /usr/local/bin/uv

WORKDIR /app

RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid app --create-home --shell /usr/sbin/nologin app

# Dependency layer: lockfile + manifests only, so a code change does not refetch wheels.
# README.md is part of the package metadata (pyproject "readme"), so hatchling needs it here.
COPY pyproject.toml uv.lock .python-version README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
RUN uv sync --frozen --no-dev

RUN mkdir -p /app/data && chown -R app:app /app
USER app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"]

# One worker on purpose: the notification loop must not run twice (PLAN.md D8).
# `python -m carhelper` (not bare uvicorn) so a missing SECRET_KEY exits with the same
# one-line, actionable error inside the container as it does locally.
CMD ["python", "-m", "carhelper"]
