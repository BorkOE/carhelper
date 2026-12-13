"""The notification worker (§9.6, D8): one tick, or the loop that keeps ticking.

The tick is a plain synchronous function taking an explicit ``now`` and a connection, so
every case — due, not due, overdue, cancelled, claimed by somebody else — is a test with a
fake clock. The loop is the only asynchronous part, and it is deliberately the only part
that is: the acceptance for this phase is a single ``--once`` run.

``--once`` is also the restart-catch-up path: there is no separate "we were down" branch.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import sqlite3
import sys
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from . import notifications, parkings
from .config import Settings
from .db import connect, parse_iso

if TYPE_CHECKING:
    from collections.abc import Sequence

log = logging.getLogger("carhelper.worker")

TICK_SECONDS = 60


@dataclass(frozen=True)
class TickReport:
    expired: int = 0
    claimed: int = 0
    sent: int = 0
    failed: int = 0
    skipped: int = 0

    def __str__(self) -> str:
        return (
            f"expired={self.expired} claimed={self.claimed} sent={self.sent}"
            f" failed={self.failed} skipped={self.skipped}"
        )


def dataset_age_hours(conn: sqlite3.Connection, *, now: datetime) -> float | None:
    """How stale the rules are, in hours (§9.5's refresh trigger and the card's data-age line)."""
    row = conn.execute("SELECT MAX(fetched_at) AS ts FROM dataset_meta").fetchone()
    if row is None or not row["ts"]:
        return None
    fetched = parse_iso(row["ts"])
    return (now - fetched).total_seconds() / 3600


def refresh_geodata(conn: sqlite3.Connection, *, settings: Settings, now: datetime) -> int | None:
    """Fetch the datasets when they are older than ``INGEST_REFRESH_HOURS``, then recompute.

    Returns the number of open parkings whose deadline changed, or ``None`` when the
    datasets were still fresh. A refresh that moves a deadline also moves the pending
    reminders (:func:`parkings.recompute_open`), which is the point of doing it at all.
    """
    age = dataset_age_hours(conn, now=now)
    # Never-ingested is not "stale": a fresh install fetches on purpose (`make ingest`), and
    # the app must not reach for the network on its own just because a table is empty.
    if age is None or age < settings.ingest_refresh_hours:
        return None

    from .ingest import ingest  # local: ingest pulls in the HTTP client and the parser

    report = ingest(settings)
    log.info("geodata refreshed: %s", report)
    if report.unchanged:
        return 0
    recomputed = parkings.recompute_open(conn, settings=settings, now=now)
    return recomputed.changed


def tick(conn: sqlite3.Connection, *, now: datetime, settings: Settings) -> TickReport:
    """One pass: expire the hopeless, then claim and deliver what is due."""
    expired = notifications.expire_overdue(conn, now=now)
    claimed = sent = failed = skipped = 0
    for row in notifications.due(conn, now=now):
        if not notifications.claim(conn, row["notification_id"], now=now):
            continue  # somebody else won the claim; this pass does nothing for it
        claimed += 1
        result = notifications.dispatch(conn, row, now=now, settings=settings)
        sent += result.sent
        failed += result.failed
        skipped += result.skipped
    report = TickReport(expired=expired, claimed=claimed, sent=sent, failed=failed, skipped=skipped)
    if claimed or expired:
        log.info("tick: %s", report)
    return report


async def run_forever(settings: Settings) -> None:
    """The in-process loop. Started from the app's lifespan when ``WORKER_ENABLED=1``."""
    log.info("worker started, ticking every %ss", TICK_SECONDS)
    while True:
        try:
            now = datetime.now(settings.tz)
            with closing(connect(settings)) as conn:
                tick(conn, now=now, settings=settings)
                refresh_geodata(conn, settings=settings, now=now)
        except Exception:  # a broken tick must not kill the loop
            log.exception("tick failed")
        await asyncio.sleep(TICK_SECONDS)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m carhelper.worker")
    parser.add_argument("--once", action="store_true", help="run a single tick and exit")
    parser.add_argument(
        "--now",
        help="pretend it is this moment (ISO 8601, e.g. 2026-12-12T18:01:00+01:00)",
    )
    parser.add_argument(
        "--ingest",
        action="store_true",
        help="also refresh the geodata when it is stale (and recompute open parkings)",
    )
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    settings = Settings.load()
    now = parse_iso(args.now) if args.now else datetime.now(settings.tz)

    if not args.once:
        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(run_forever(settings))
        return 0

    with closing(connect(settings)) as conn:
        report = tick(conn, now=now, settings=settings)
        if args.ingest:
            changed = refresh_geodata(conn, settings=settings, now=now)
            if changed:
                print(f"geodata refreshed, {changed} deadline(s) recomputed")
    if args.json:
        print(json.dumps(report.__dict__, default=str))
    else:
        print(f"{now.isoformat(timespec='seconds')}  {report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
