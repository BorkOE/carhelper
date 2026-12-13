"""Command line entry points: ``ingest``, ``near``, ``status``, ``deadline-table``,
``create-admin``.

    uv run python -m carhelper.cli ingest [--source miljoparkering=file:…] [--force] [--report]
    uv run python -m carhelper.cli near --lat 55.602857 --lon 12.977609
    uv run python -m carhelper.cli status
    uv run python -m carhelper.cli deadline-table
    CARHELPER_ADMIN_PASSWORD=… uv run python -m carhelper.cli create-admin --username oskar

``ingest`` is what the daily worker and phase 7's deployment call; ``near`` is the
verification tool for PLAN.md §9.3; ``deadline-table`` prints §9.2 from the engine so a
later agent can diff the plan against the code; ``create-admin`` is the only way an install
gets its first account (invariant 10 — there is no signup route).
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from . import cars, users
from .config import ConfigError, Settings
from .db import connect, init_db
from .deadlines import Deadline, DeadlineState, WarningTimes, compute, warn_times
from .geo import nearby
from .ingest import MILJOPARKERING, PARKERINGSAVGIFTER, IngestError, IngestReport, ingest
from .rules import Ban, format_window, ordinal_sv
from .security import revoke_user_sessions

PROG = "carhelper"
ADMIN_PASSWORD_ENV = "CARHELPER_ADMIN_PASSWORD"


def _print_report(report: IngestReport) -> None:
    for summary in report.datasets:
        suffix = f", {summary.area_codes} områdeskoder" if summary.area_codes else ""
        other = f", {summary.other_rules} utan datumregel" if summary.other_rules else ""
        print(
            f"  {summary.name}: {summary.features} features{suffix}{other}, "
            f"dataset {summary.dataset_timestamp or '?'}, "
            f"{'loaded' if summary.loaded else 'unchanged'}"
        )
        print(f"    source: {summary.source}")
        print(f"    sha256: {summary.sha256[:16]}…")
        for warning in summary.warnings[:10]:
            print(f"    warning: {warning}")
        extra = len(summary.warnings) - 10
        if extra > 0:
            print(f"    … and {extra} more warnings")
    print(f"  took {report.duration_ms} ms")


def _cmd_ingest(args: argparse.Namespace, settings: Settings) -> int:
    sources: dict[str, str] = {}
    for raw in args.source or []:
        name, sep, value = raw.partition("=")
        if not sep or name not in {MILJOPARKERING.name, PARKERINGSAVGIFTER.name}:
            print(
                f"{PROG}: --source expects {MILJOPARKERING.name}=… or "
                f"{PARKERINGSAVGIFTER.name}=…, got {raw!r}",
                file=sys.stderr,
            )
            return 2
        sources[name] = value
    try:
        report = ingest(settings, sources=sources, force=args.force)
    except IngestError as exc:
        print(f"{PROG}: ingest aborted, rules unchanged: {exc}", file=sys.stderr)
        return 2

    line = report.ok_line()
    print(line.replace("ok:", "unchanged:", 1) if report.unchanged else line)
    if args.report:
        _print_report(report)
    return 0


def _cmd_near(args: argparse.Namespace, settings: Settings) -> int:
    now = datetime.now(settings.tz)
    conn = connect(settings)
    try:
        result = nearby(
            conn,
            args.lon,
            args.lat,
            miljo_radius_m=args.radius or settings.geo_miljo_radius_m,
            section_radius_m=args.section_radius or settings.geo_section_radius_m,
            now=now,
        )
    finally:
        conn.close()

    if args.json:
        print(
            json.dumps(
                {
                    "miljo": [
                        {
                            "gid": hit.gid,
                            "distance_m": hit.distance_m,
                            "day": hit.day,
                            "start_hour": hit.start_hour,
                            "end_hour": hit.end_hour,
                            "next_ban": hit.next_ban.isoformat() if hit.next_ban else None,
                        }
                        for hit in result.miljo
                    ],
                    "sections": [
                        {
                            "gid": hit.gid,
                            "distance_m": hit.distance_m,
                            "area_codes": list(hit.area_codes),
                            "taxa": hit.taxa,
                            "places": hit.places,
                        }
                        for hit in result.sections
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    print(f"near {args.lat:.6f},{args.lon:.6f}  (now {now:%Y-%m-%d %H:%M} {now.tzname()})")
    print(f"miljöparkering: {len(result.miljo)}")
    for hit in result.miljo:
        next_ban = f"{hit.next_ban:%Y-%m-%d %H:%M}" if hit.next_ban else "aldrig"
        print(
            f"  {hit.distance_m:5.1f} m  gid {hit.gid}  den {ordinal_sv(hit.day)} "
            f"{format_window(hit.start_hour, hit.end_hour)}  nästa {next_ban}"
        )
    print(f"parkeringssträckor: {len(result.sections)}")
    for hit in result.sections:
        areas = ", ".join(hit.area_codes) if hit.area_codes else "ingen boendekod"
        places = f"{hit.places} platser" if hit.places else "okänt antal"
        taxa = f"  {hit.taxa}" if hit.taxa else ""
        print(f"  {hit.distance_m:5.1f} m  gid {hit.gid}  {areas}  {places}{taxa}")
    if not result.miljo and not result.sections:
        print("  inga träffar — är geodatan inläst? kör `ingest` först")
    return 0


def _cmd_status(args: argparse.Namespace, settings: Settings) -> int:
    conn = connect(settings)
    try:
        rows = conn.execute("SELECT * FROM dataset_meta ORDER BY dataset").fetchall()
        miljo = conn.execute("SELECT COUNT(*) AS n FROM miljo_rules").fetchone()["n"]
        sections = conn.execute("SELECT COUNT(*) AS n FROM park_sections").fetchone()["n"]
        has_rtree = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'miljo_rules_rtree'"
            ).fetchone()
            is not None
        )
    finally:
        conn.close()

    if args.json:
        print(
            json.dumps(
                {
                    "miljo_rules": miljo,
                    "park_sections": sections,
                    "rtree": has_rtree,
                    "datasets": [dict(row) for row in rows],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    print(f"database: {settings.database_path}")
    print(f"miljöregler: {miljo}")
    print(f"parkeringssträckor: {sections}")
    print(f"rtree: {'ja' if has_rtree else 'nej (bbox-scan)'}")
    for row in rows:
        print(
            f"  {row['dataset']}: {row['feature_count']} features, "
            f"dataset {row['dataset_timestamp'] or '?'}, "
            f"fetched {row['fetched_at']}, checked {row['checked_at']}, "
            f"load_version {row['load_version']}"
        )
    if not rows:
        print("  ingen geodata inläst än — kör `ingest`")
    return 0


@dataclass(frozen=True)
class DeadlineCase:
    """One row of PLAN.md §9.2: the plan's table expressed as data."""

    id: str
    parked_at: str  # local wall clock, "YYYY-MM-DD HH:MM"
    rules: tuple[Ban, ...]
    permit_max_days: int
    note: str


# PLAN.md §9.2, row for row. §9.2 is the specification; this list is what `deadline-table`
# prints and what tests/test_deadlines.py asserts, so the plan and the engine cannot drift.
# Warnings are computed with `not_before = parked_at` (a parking is normally logged at the
# moment it happens), which is why a warning that would precede the parking is "suppressed".
DEADLINE_CASES: tuple[DeadlineCase, ...] = (
    DeadlineCase("A", "2026-12-12 16:30", (Ban(13, 8, 12),), 7, "ban tomorrow"),
    DeadlineCase("B", "2026-12-12 16:30", (Ban(17, 8, 12),), 7, "ban beats 7-day"),
    DeadlineCase("C", "2026-12-12 16:30", (), 7, "no ban → 7-day only"),
    DeadlineCase("D", "2026-12-12 16:30", (Ban(7, 8, 12),), 7, "this month's ban already passed"),
    DeadlineCase("E", "2026-12-13 09:00", (Ban(13, 8, 12),), 7, "parked inside an active ban"),
    DeadlineCase(
        "F", "2026-12-13 12:00", (Ban(13, 8, 12),), 7, "parked at the minute the ban ends"
    ),
    DeadlineCase(
        "G", "2026-12-12 16:30", (Ban(17, 18, 22),), 0, "guest without permit, evening ban"
    ),
    DeadlineCase("H", "2026-12-12 16:30", (), 0, "guest, no ban nearby"),
    DeadlineCase(
        "I", "2027-02-01 10:00", (Ban(30, 8, 12),), 7, "rule on the 30th does not occur in February"
    ),
    DeadlineCase("J", "2027-03-27 22:00", (Ban(28, 8, 12),), 7, "DST starts 28 Mar 02:00"),
    DeadlineCase("K", "2027-03-27 22:00", (), 7, "7 days across the DST switch"),
    DeadlineCase(
        "L",
        "2026-12-13 07:59",
        (Ban(13, 8, 12),),
        0,
        "ban in one minute; no warning can precede the log",
    ),
    DeadlineCase(
        "M", "2026-12-12 16:30", (Ban(15, 8, 12), Ban(14, 12, 16)), 7, "two rules, earliest wins"
    ),
)

DEADLINE_TABLE_HEADER = (
    "| Case | Parked at | Rules (day:hours) | Permit d | Deadline | State | Reason "
    "| Chill warn | Critical warn | Note |"
)


def run_deadline_case(
    case: DeadlineCase, tz: str = "Europe/Stockholm"
) -> tuple[Deadline, WarningTimes]:
    """Compute one §9.2 row: the deadline and the warnings as of the parking itself."""
    parked_at = datetime.strptime(case.parked_at, "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo(tz))
    deadline = compute(parked_at, case.rules, case.permit_max_days)
    return deadline, warn_times(deadline, not_before=parked_at)


def _stamp(moment: datetime | None, *, with_zone: bool) -> str:
    if moment is None:
        return "–"
    return moment.strftime("%Y-%m-%d %H:%M %Z" if with_zone else "%Y-%m-%d %H:%M").strip()


def _warn_cell(deadline: Deadline, value: datetime | None) -> str:
    if deadline.state is not DeadlineState.OK:
        return "–"  # nothing to warn about: illegal already, or no known limit (§9.6)
    if value is None:
        return "suppressed (before park)"
    return _stamp(value, with_zone=False)


def render_deadline_table(cases: tuple[DeadlineCase, ...] = DEADLINE_CASES) -> list[str]:
    """The §9.2 table as markdown lines (header, separator, one line per case)."""
    lines = [DEADLINE_TABLE_HEADER, "|" + "---|" * 10]
    for case in cases:
        deadline, warnings = run_deadline_case(case)
        rules = (
            ", ".join(f"{ban.day}:{ban.start_hour:02d}–{ban.end_hour:02d}" for ban in case.rules)
            or "—"
        )
        cells = [
            case.id,
            case.parked_at,
            rules,
            str(case.permit_max_days),
            _stamp(deadline.at, with_zone=True),
            str(deadline.state),
            deadline.reason,
            _warn_cell(deadline, warnings.chill_at),
            _warn_cell(deadline, warnings.critical_at),
            case.note,
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return lines


def _cmd_deadline_table(args: argparse.Namespace, settings: Settings | None) -> int:
    for line in render_deadline_table():
        print(line)
    return 0


def _read_admin_password() -> str | None:
    """The password from the environment, stdin or a prompt — never from argv.

    argv is visible to every process on the machine (``ps``), which is why the plan forbids
    it; the environment is the documented non-interactive path (§12 phase 3).
    """
    from_env = os.environ.get(ADMIN_PASSWORD_ENV)
    if from_env:
        return from_env

    if not sys.stdin.isatty():
        line = sys.stdin.readline().strip()
        if not line:
            print(
                f"{PROG}: no password. Set {ADMIN_PASSWORD_ENV} or pipe one on stdin.",
                file=sys.stderr,
            )
        return line or None

    first = getpass.getpass("Lösenord: ")
    if first != getpass.getpass("Lösenord igen: "):
        print(f"{PROG}: lösenorden är inte lika.", file=sys.stderr)
        return None
    return first


def _cmd_create_admin(args: argparse.Namespace, settings: Settings) -> int:
    """Create the first admin, or (idempotently) reset the password of an existing user."""
    now = datetime.now(UTC)
    # A fresh install has no database file yet; the schema is what the app would create at
    # boot, so the first admin can be made before the container has ever started.
    init_db(settings)
    conn = connect(settings)
    try:
        admins = users.count_admins(conn)
        if admins and not args.force:
            print(
                f"{PROG}: det finns redan {admins} admin. Kör med --force för att skapa en till "
                "eller återställa lösenordet.",
                file=sys.stderr,
            )
            return 2

        password = _read_admin_password()
        if password is None:
            return 2

        existing = users.get_by_username(conn, args.username)
        try:
            if existing is None:
                user = users.create_user(
                    conn,
                    username=args.username,
                    display_name=args.display_name or args.username,
                    password=password,
                    now=now,
                    is_admin=True,
                )
                print(f"ok: admin {user.username} skapad")
            else:
                users.check_password(password)
                users.set_password(conn, existing.id, password, now=now)
                user = users.set_admin(conn, existing.id, True)
                revoked = revoke_user_sessions(conn, existing.id)
                print(
                    f"ok: {user.username} fanns redan — lösenord uppdaterat "
                    f"({revoked} session(er) avslutade)"
                )
        except users.UserError as exc:
            print(f"{PROG}: {exc}", file=sys.stderr)
            return 2
    finally:
        conn.close()
    return 0


def _cmd_create_car(args: argparse.Namespace, settings: Settings) -> int:
    """Create the first car without a browser, and make an existing user its owner."""
    now = datetime.now(UTC)
    init_db(settings)
    conn = connect(settings)
    try:
        owner = users.get_by_username(conn, args.owner)
        if owner is None:
            print(f"{PROG}: användaren {args.owner!r} finns inte.", file=sys.stderr)
            return 2
        try:
            car = cars.create(
                conn,
                name=args.name,
                owner_id=owner.id,
                now=now,
                plate=args.plate,
                permit_area=args.permit_area,
                permit_max_days=args.permit_days,
            )
        except cars.CarError as exc:
            print(f"{PROG}: {exc}", file=sys.stderr)
            return 2
        print(
            f"ok: bilen {car.name} skapad (id {car.id}, ägare {owner.username}"
            f"{', boendekod ' + car.permit_area if car.permit_area else ''})"
        )
    finally:
        conn.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=PROG, description="Carhelper maintenance CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    ingest_parser = sub.add_parser("ingest", help="download and load the Malmö datasets")
    ingest_parser.add_argument(
        "--source",
        action="append",
        metavar="NAME=file:PATH",
        help="read a dataset from a local file instead of the portal (repeatable)",
    )
    ingest_parser.add_argument("--force", action="store_true", help="reload even if unchanged")
    ingest_parser.add_argument("--report", action="store_true", help="print data-quality details")
    ingest_parser.set_defaults(func=_cmd_ingest)

    near_parser = sub.add_parser("near", help="show the rules near a coordinate")
    near_parser.add_argument("--lat", type=float, required=True)
    near_parser.add_argument("--lon", type=float, required=True)
    near_parser.add_argument("--radius", type=float, default=None, help="miljö search radius (m)")
    near_parser.add_argument(
        "--section-radius", type=float, default=None, help="parking-section radius (m)"
    )
    near_parser.add_argument("--json", action="store_true")
    near_parser.set_defaults(func=_cmd_near)

    status_parser = sub.add_parser("status", help="show what is loaded")
    status_parser.add_argument("--json", action="store_true")
    status_parser.set_defaults(func=_cmd_status)

    table_parser = sub.add_parser(
        "deadline-table",
        help="print the PLAN.md §9.2 deadline table from the engine (no DB, no secrets)",
    )
    table_parser.set_defaults(func=_cmd_deadline_table, needs_settings=False)

    admin_parser = sub.add_parser("create-admin", help="bootstrap or reset the first admin")
    admin_parser.add_argument("--username", required=True)
    admin_parser.add_argument("--display-name", default=None)
    admin_parser.add_argument(
        "--force",
        action="store_true",
        help="create another admin (or reset this one) even though an admin already exists",
    )
    admin_parser.set_defaults(func=_cmd_create_admin)

    car_parser = sub.add_parser("create-car", help="create a car and make a user its owner")
    car_parser.add_argument("--name", required=True)
    car_parser.add_argument("--owner", required=True, help="existing username of the owner")
    car_parser.add_argument("--plate", default=None)
    car_parser.add_argument("--permit-area", default=None, help="e.g. GK-Z")
    car_parser.add_argument("--permit-days", default=None, help="max stay in the permit area")
    car_parser.set_defaults(func=_cmd_create_car)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not getattr(args, "needs_settings", True):
        return args.func(args, None)
    try:
        settings = Settings.load()
    except ConfigError as exc:
        print(f"{PROG}: {exc}", file=sys.stderr)
        return 1
    return args.func(args, settings)


if __name__ == "__main__":
    raise SystemExit(main())
