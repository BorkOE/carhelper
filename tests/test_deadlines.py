"""The deadline engine against PLAN.md §9.1/§9.2 (§12 phase 2).

Two independent ways of pinning the behaviour:

* the 13 rows of §9.2 written out as expectations here, and
* ``test_plan_markdown_matches_the_engine``, which parses the table out of PLAN.md and
  diffs it against the engine's own rendering — so the plan and the code cannot drift,
  and "the printed table matches §9.2 row for row" is checked, not asserted in prose.

Plus the edges §9.2 does not cover: month ends, both DST directions, backdated parkings
(R16, invariant 18) and a 200-case property test for invariants 3, 4 and 5.
"""

from __future__ import annotations

import ast
import inspect
import random
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from carhelper import deadlines as engine
from carhelper.cli import DEADLINE_CASES, render_deadline_table
from carhelper.deadlines import (
    KIND_MILJO,
    KIND_PERMIT,
    NO_RULE_REASON,
    DeadlineState,
    WarningTimes,
    compute,
    miljo_reason,
    permit_reason,
    warn_times,
)
from carhelper.rules import Ban, ban_active, next_ban_start

TZ = ZoneInfo("Europe/Stockholm")
PLAN = Path(__file__).resolve().parents[1] / "PLAN.md"


def at(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=TZ)


def stamp(moment: datetime | None) -> str | None:
    return None if moment is None else moment.strftime("%Y-%m-%d %H:%M")


# --- §9.2: the verified table, as expectations ---------------------------------------

TABLE_CASES = {
    # case: (deadline, state, reason, chill, critical)
    "A": (
        "2026-12-13 08:00",
        "OK",
        "miljöparkering 13:e 08–12",
        "2026-12-12 18:00",
        "2026-12-13 07:00",
    ),
    "B": (
        "2026-12-17 08:00",
        "OK",
        "miljöparkering 17:e 08–12",
        "2026-12-16 18:00",
        "2026-12-17 07:00",
    ),
    "C": ("2026-12-19 16:30", "OK", "permit 7 days", "2026-12-18 18:00", "2026-12-19 12:30"),
    "D": ("2026-12-19 16:30", "OK", "permit 7 days", "2026-12-18 18:00", "2026-12-19 12:30"),
    "E": ("2026-12-13 09:00", "ILLEGAL_NOW", "ban active (day 13)", None, None),
    "F": ("2026-12-20 12:00", "OK", "permit 7 days", "2026-12-19 18:00", "2026-12-20 08:00"),
    "G": (
        "2026-12-17 18:00",
        "OK",
        "miljöparkering 17:e 18–22",
        "2026-12-16 18:00",
        "2026-12-17 14:00",
    ),
    "H": (None, "NO_KNOWN_LIMIT", "no rule known", None, None),
    "I": ("2027-02-08 10:00", "OK", "permit 7 days", "2027-02-07 18:00", "2027-02-08 07:00"),
    "J": ("2027-03-28 08:00", "OK", "miljöparkering 28:e 08–12", None, "2027-03-28 07:00"),
    "K": ("2027-04-03 22:00", "OK", "permit 7 days", "2027-04-02 18:00", "2027-04-03 18:00"),
    "L": ("2026-12-13 08:00", "OK", "miljöparkering 13:e 08–12", None, None),
    "M": (
        "2026-12-14 12:00",
        "OK",
        "miljöparkering 14:e 12–16",
        "2026-12-13 18:00",
        "2026-12-14 08:00",
    ),
}


@pytest.mark.parametrize("case", DEADLINE_CASES, ids=lambda case: case.id)
def test_plan_table(case) -> None:
    expected_at, expected_state, expected_reason, expected_chill, expected_critical = TABLE_CASES[
        case.id
    ]
    parked_at = at(case.parked_at)
    deadline = compute(parked_at, case.rules, case.permit_max_days)
    warnings = warn_times(deadline, not_before=parked_at)

    assert str(deadline.state) == expected_state
    assert stamp(deadline.at) == expected_at
    assert deadline.reason == expected_reason
    assert stamp(warnings.chill_at) == expected_chill
    assert stamp(warnings.critical_at) == expected_critical


def test_the_case_list_covers_the_whole_plan_table() -> None:
    assert [case.id for case in DEADLINE_CASES] == list(TABLE_CASES)


def _markdown_rows(lines: list[str]) -> list[list[str]]:
    rows = []
    for line in lines:
        stripped = line.strip()
        if not stripped.startswith("|") or set(stripped) <= {"|", "-", " "}:
            continue
        rows.append([cell.strip().replace("**", "") for cell in stripped.strip("|").split("|")])
    return rows


def test_plan_markdown_matches_the_engine() -> None:
    """PLAN.md §9.2 and ``deadline-table`` must print the same grid, cell for cell."""
    text = PLAN.read_text(encoding="utf-8")
    start = text.index("### 9.2")
    plan_rows = _markdown_rows(text[start : text.index("### 9.3", start)].splitlines())
    engine_rows = _markdown_rows(render_deadline_table())

    assert len(plan_rows) == len(engine_rows) == len(DEADLINE_CASES) + 1
    for plan_row, engine_row in zip(plan_rows, engine_rows, strict=True):
        assert plan_row == engine_row, f"plan and engine disagree:\n{plan_row}\n{engine_row}"


# --- invariants 3, 4, 5 and the shapes the engine must refuse ------------------------


@pytest.mark.parametrize("case", DEADLINE_CASES, ids=lambda case: case.id)
def test_invariant_3_deadline_is_never_before_the_parking(case) -> None:
    parked_at = at(case.parked_at)
    deadline = compute(parked_at, case.rules, case.permit_max_days)
    if deadline.state is DeadlineState.ILLEGAL_NOW:
        assert deadline.at == parked_at
    else:
        assert deadline.at is None or deadline.at >= parked_at
    # Invariant 2: a deadline never exists without a reason.
    assert deadline.reason


def test_illegal_now_beats_every_future_candidate() -> None:
    """Invariant 4: inside a ban window the answer is "now", never a future date."""
    parked_at = at("2026-12-13 09:00")
    deadline = compute(parked_at, (Ban(13, 8, 12), Ban(20, 8, 12)), 7)
    assert deadline.state is DeadlineState.ILLEGAL_NOW
    assert deadline.at == parked_at
    assert deadline.ban == Ban(13, 8, 12)
    assert deadline.kind == KIND_MILJO
    assert deadline.reason == "ban active (day 13)"


def test_ban_that_ends_at_the_minute_of_parking_is_not_active() -> None:
    """Case F: the window is half-open, so 12:00 is outside 08–12."""
    deadline = compute(at("2026-12-13 12:00"), (Ban(13, 8, 12),), 7)
    assert deadline.state is DeadlineState.OK
    assert stamp(deadline.at) == "2026-12-20 12:00"
    assert deadline.reason == permit_reason(7)


def test_no_rules_and_no_permit_is_no_known_limit() -> None:
    deadline = compute(at("2026-12-12 16:30"), (), 0)
    assert deadline.state is DeadlineState.NO_KNOWN_LIMIT
    assert deadline.at is None
    assert deadline.reason == NO_RULE_REASON
    assert deadline.kind is None and deadline.ban is None
    assert warn_times(deadline, not_before=at("2026-12-12 16:30")) == WarningTimes(None, None)


def test_a_negative_permit_window_means_no_permit() -> None:
    assert compute(at("2026-12-12 16:30"), (), -3).state is DeadlineState.NO_KNOWN_LIMIT


def test_a_permit_never_shadows_an_earlier_ban() -> None:
    deadline = compute(at("2026-12-12 16:30"), (Ban(13, 8, 12),), 7)
    assert deadline.at == at("2026-12-13 08:00")


def test_a_tie_goes_to_the_miljoparkering_rule() -> None:
    """The 7-day clock and a ban start at the same minute: name the ban."""
    deadline = compute(at("2026-12-12 08:00"), (Ban(19, 8, 12),), 7)
    assert deadline.at == at("2026-12-19 08:00")
    assert deadline.kind == KIND_MILJO
    assert deadline.reason == "miljöparkering 19:e 08–12"


def test_candidates_are_returned_sorted_and_complete() -> None:
    deadline = compute(at("2026-12-12 16:30"), (Ban(15, 8, 12), Ban(14, 12, 16)), 7)
    assert [stamp(candidate.at) for candidate in deadline.candidates] == [
        "2026-12-14 12:00",
        "2026-12-15 08:00",
        "2026-12-19 16:30",
    ]
    assert [candidate.kind for candidate in deadline.candidates] == [
        KIND_MILJO,
        KIND_MILJO,
        KIND_PERMIT,
    ]


def test_duplicate_rules_are_collapsed() -> None:
    deadline = compute(at("2026-12-12 16:30"), (Ban(13, 8, 12), Ban(13, 8, 12), (13, 8, 12)), 0)
    assert len(deadline.candidates) == 1


def test_rules_may_arrive_as_plain_triples() -> None:
    """Phase 5 reads rows out of ``miljo_rules``; a triple must not need a wrapper type."""
    deadline = compute(at("2026-12-12 16:30"), [(13, 8, 12)], 0)
    assert deadline.ban == Ban(13, 8, 12)


def test_naive_datetimes_are_refused() -> None:
    naive = datetime(2026, 12, 12, 16, 30)
    with pytest.raises(ValueError, match="timezone-aware"):
        compute(naive, (Ban(13, 8, 12),), 7)
    with pytest.raises(ValueError, match="timezone-aware"):
        warn_times(compute(at("2026-12-12 16:30"), (), 7), not_before=naive)


def test_is_passed_is_a_question_about_now_not_a_state() -> None:
    """Invariant 19/§9.4: a retro logging is still ``OK`` with a deadline in the past."""
    deadline = compute(at("2026-12-10 18:00"), (Ban(13, 8, 12),), 7)
    assert deadline.state is DeadlineState.OK
    assert deadline.is_passed(at("2026-12-13 09:00")) is True
    assert deadline.is_passed(at("2026-12-13 07:00")) is False
    assert compute(at("2026-12-12 16:30"), (), 0).is_passed(at("2027-01-01 00:00")) is False


# --- month ends and both DST directions (invariant 12) ------------------------------


def test_the_ban_on_the_30th_lands_in_a_30_day_month() -> None:
    deadline = compute(at("2027-04-29 09:00"), (Ban(30, 8, 12),), 0)
    assert stamp(deadline.at) == "2027-04-30 08:00"


def test_a_ban_that_already_ended_this_month_rolls_past_a_short_month() -> None:
    """Case I without the permit: January's 30th has gone, February has no 30th."""
    deadline = compute(at("2027-01-30 12:00"), (Ban(30, 8, 12),), 0)
    assert stamp(deadline.at) == "2027-03-30 08:00"


def test_autumn_dst_keeps_the_wall_clock_deadline() -> None:
    """Swedish DST ends 2027-10-31 at 03:00; the ban is still at 08:00 local."""
    deadline = compute(at("2027-10-30 22:00"), (Ban(31, 8, 12),), 0)
    assert stamp(deadline.at) == "2027-10-31 08:00"
    assert deadline.at.tzname() == "CET"
    assert deadline.at.utcoffset() == timedelta(hours=1)


def test_spring_dst_moves_the_deadline_to_cest() -> None:
    """Case J: the ban at 08:00 on the switch day is 06:00 UTC, not 07:00 UTC."""
    deadline = compute(at("2027-03-27 22:00"), (Ban(28, 8, 12),), 7)
    assert deadline.at.tzname() == "CEST"
    assert deadline.at.utcoffset() == timedelta(hours=2)
    assert deadline.at.astimezone(ZoneInfo("UTC")).strftime("%H:%M") == "06:00"


def test_permit_days_are_wall_clock_days_across_a_dst_switch() -> None:
    """Case K: seven *days* means seven dates, so 167 real hours, not 168 (§9.2 note)."""
    parked_at = at("2027-03-27 22:00")
    deadline = compute(parked_at, (), 7)
    assert deadline.at is not None
    assert stamp(deadline.at) == "2027-04-03 22:00"
    assert deadline.at.utcoffset() == timedelta(hours=2)
    # Same-zone subtraction in Python is naive wall-clock arithmetic; the real elapsed
    # time needs a common zone. Either way the printed deadline is the same wall clock.
    assert deadline.at - parked_at == timedelta(days=7)
    utc = ZoneInfo("UTC")
    assert deadline.at.astimezone(utc) - parked_at.astimezone(utc) == timedelta(days=6, hours=23)


# --- backdating (R16, invariant 18) -------------------------------------------------


def test_a_backdated_parking_whose_deadline_passed_gets_no_warnings() -> None:
    parked_at = at("2026-12-10 18:00")
    deadline = compute(parked_at, (Ban(13, 8, 12),), 7)
    assert stamp(deadline.at) == "2026-12-13 08:00"
    warnings = warn_times(deadline, not_before=at("2026-12-20 10:00"))
    assert warnings == WarningTimes(None, None)
    assert warnings.any is False


def test_only_the_critical_warning_survives_a_late_logging() -> None:
    deadline = compute(at("2026-12-12 16:30"), (Ban(13, 8, 12),), 7)
    warnings = warn_times(deadline, not_before=at("2026-12-13 05:00"))
    assert warnings.chill_at is None  # 18:00 the evening before had passed
    assert stamp(warnings.critical_at) == "2026-12-13 07:00"
    assert warnings.any is True


def test_both_warnings_can_be_gone_while_the_deadline_is_still_ahead() -> None:
    """Case L: parked 07:59 for an 08:00 ban — no warning may precede the logging."""
    parked_at = at("2026-12-13 07:59")
    deadline = compute(parked_at, (Ban(13, 8, 12),), 0)
    assert deadline.state is DeadlineState.OK
    assert warn_times(deadline, not_before=parked_at) == WarningTimes(None, None)


@pytest.mark.parametrize("case", DEADLINE_CASES, ids=lambda case: case.id)
def test_warnings_are_never_earlier_than_the_moment_they_describe(case) -> None:
    parked_at = at(case.parked_at)
    deadline = compute(parked_at, case.rules, case.permit_max_days)
    for not_before in (parked_at, at("2026-12-13 05:00"), at("2027-04-02 20:00")):
        warnings = warn_times(deadline, not_before=not_before)
        for warned in (warnings.chill_at, warnings.critical_at):
            if warned is None:
                continue
            assert warned > not_before  # invariant 18: dropped, never clamped
            assert deadline.at is not None and warned <= deadline.at


# --- tunables ----------------------------------------------------------------------


def test_warn_tunables_and_the_morning_floor() -> None:
    deadline = compute(at("2026-12-12 16:30"), (Ban(13, 8, 12),), 7)

    # 12 h before 08:00 is 20:00 the day before; the floor of 06:00 does not bite.
    twelve = warn_times(
        deadline,
        not_before=at("2026-12-12 16:30"),
        critical_hours_before=12,
        critical_earliest_local=time(6, 0),
    )
    assert stamp(twelve.critical_at) == "2026-12-12 20:00"

    # A 04:00 warning is floored to 07:00 local on the deadline's own date.
    assert stamp(warn_times(deadline, not_before=at("2026-12-12 16:30")).critical_at) == (
        "2026-12-13 07:00"
    )

    # A deadline midday keeps the full four hours.
    midday = compute(at("2026-12-12 16:30"), (Ban(13, 12, 16),), 0)
    assert stamp(warn_times(midday, not_before=at("2026-12-12 16:30")).critical_at) == (
        "2026-12-13 08:00"
    )

    # Two evenings out, at 20:30, from a logging that is still early enough.
    early = warn_times(
        deadline,
        not_before=at("2026-12-10 00:00"),
        chill_days_before=2,
        chill_local_time=time(20, 30),
    )
    assert stamp(early.chill_at) == "2026-12-11 20:30"
    # The same settings from the parking itself put that instant before it: dropped.
    assert (
        warn_times(
            deadline,
            not_before=at("2026-12-12 16:30"),
            chill_days_before=2,
            chill_local_time=time(20, 30),
        ).chill_at
        is None
    )


# --- property test: invariants 3, 4 and 5 over random input -------------------------


def test_property_deadline_is_consistent_with_its_trigger() -> None:
    """200 random parkings: the deadline is legal and its stated rule is the one that wins."""
    rng = random.Random(20261212)
    windows = [(8, 12), (12, 16), (18, 22)]

    for _ in range(200):
        start = datetime(rng.randint(2026, 2029), rng.randint(1, 12), 1, tzinfo=TZ)
        parked_at = start + timedelta(
            days=rng.randint(0, 364), hours=rng.randint(0, 23), minutes=rng.randint(0, 59)
        )
        rules = tuple(
            Ban(rng.randint(1, 30), *rng.choice(windows)) for _ in range(rng.randint(0, 3))
        )
        permit = rng.choice((0, 7))

        deadline = compute(parked_at, rules, permit)

        # Invariant 2: never a deadline without a reason.
        assert deadline.reason

        if deadline.state is DeadlineState.ILLEGAL_NOW:
            # Invariant 4: illegal now, and the ban really is running.
            assert deadline.at == parked_at
            assert deadline.ban in rules
            assert ban_active(
                deadline.ban.day, deadline.ban.start_hour, deadline.ban.end_hour, parked_at
            )
            continue

        # Invariant 3.
        assert deadline.at is None or deadline.at >= parked_at

        if deadline.kind == KIND_PERMIT:
            assert deadline.at == parked_at + timedelta(days=permit)
        elif deadline.kind == KIND_MILJO:
            assert deadline.ban is not None and deadline.at is not None
            assert deadline.at == next_ban_start(
                deadline.ban.day, deadline.ban.start_hour, parked_at
            )
            assert deadline.reason == miljo_reason(deadline.ban)
        else:
            assert deadline.state is DeadlineState.NO_KNOWN_LIMIT
            assert deadline.at is None

        # Invariants 5 + 17: the same input gives the same answer, and nothing warns early.
        assert compute(parked_at, rules, permit) == deadline
        warn_times(deadline, not_before=parked_at)


def test_the_engine_never_reads_a_clock() -> None:
    """Invariant 5 enforced structurally: no ``now()``/``today()`` call in the module."""
    tree = ast.parse(inspect.getsource(engine))
    clock_calls = [
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"now", "today", "utcnow"}
    ]
    assert clock_calls == []


def test_reason_strings_are_stable_for_the_database() -> None:
    """These land in ``parkings.deadline_reason`` and are shown verbatim in history."""
    assert miljo_reason(Ban(1, 8, 12)) == "miljöparkering 1:a 08–12"
    assert miljo_reason(Ban(22, 18, 22)) == "miljöparkering 22:a 18–22"
    assert miljo_reason(Ban(13, 8, 12)) == "miljöparkering 13:e 08–12"
    assert permit_reason(7) == "permit 7 days"
    assert permit_reason(14) == "permit 14 days"
