"""``python -m carhelper`` — the canonical way to run the app locally."""

from __future__ import annotations

import uvicorn

from .config import ConfigError, Settings


def main() -> int:
    try:
        settings = Settings.load()
    except ConfigError as exc:
        # One line, no traceback: the message already says how to fix it.
        print(f"carhelper: {exc}")
        return 1
    uvicorn.run(
        "carhelper.app:create_app",
        factory=True,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        # One worker on purpose: the notification loop in phase 5 must not run twice.
        workers=1,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
