"""The deadline engine: pure functions from a parking time and a rule set to a deadline.

PLAN.md §9.1 is the specification, §9.2 is the test table and §5.2 carries the invariants
this module must not break:

* 2 — state, instant, reason and confidence are written together (the caller stores them
  from one ``Deadline``, so a deadline cannot exist without a reason);
* 3 — ``at >= parked_at``, and ``at == parked_at`` only for ``ILLEGAL_NOW``;
* 4 — parking inside an active ban window is ``ILLEGAL_NOW``, never a future deadline;
* 5 — a pure function of ``(parked_at, rule set, permit_max_days)``: no clock, no DB, no
  network, and no "now" hidden in here;
* 17 — ``time_source``/``position_source`` never enter the maths;
* 19 — a parking logged far in the past still gets its deadline computed (the caller
  renders it as passed; the engine does not suppress it).

A ``Ban`` from :mod:`carhelper.rules` is the rule type the whole codebase already uses, so
"rule set" means "tuple of bans" both here and in the geodata layer.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import StrEnum

from .rules import Ban, ban_active, next_ban_start, ordinal_sv

KIND_MILJO = "miljo"
KIND_PERMIT = "permit"

NO_RULE_REASON = "no rule known"


class DeadlineState(StrEnum):
    """Mirrors the ``parkings.deadline_state`` CHECK constraint (§8)."""

    OK = "OK"
    ILLEGAL_NOW = "ILLEGAL_NOW"
    NO_KNOWN_LIMIT = "NO_KNOWN_LIMIT"


@dataclass(frozen=True)
class Candidate:
    """One reason the car must move, with the instant it applies from."""

    at: datetime
    kind: str
    reason: str
    ban: Ban | None = None


@dataclass(frozen=True)
class Deadline:
    """The answer the UI renders: when, why, and every rule that was considered."""

    parked_at: datetime
    state: DeadlineState
    at: datetime | None
    reason: str
    kind: str | None
    ban: Ban | None
    candidates: tuple[Candidate, ...] = ()

    def is_passed(self, now: datetime) -> bool:
        """True when the car is already past its legal time (§9.4's red card state).

        Not a fourth state on purpose: the schema CHECK allows three, and "passed" is a
        property of the deadline relative to now, not of the deadline itself.
        """
        return self.at is not None and self.at < now


def miljo_reason(ban: Ban) -> str:
    """The reason string stored in ``parkings.deadline_reason`` and cited in §9.2."""
    return f"miljöparkering {ordinal_sv(ban.day)} {ban.start_hour:02d}–{ban.end_hour:02d}"


def permit_reason(days: int) -> str:
    return f"permit {days} days"


def _as_bans(rules: Iterable[Ban | tuple[int, int, int]]) -> tuple[Ban, ...]:
    """Accept ``Ban`` objects or ``(day, start_hour, end_hour)`` triples, deduplicated.

    Order is preserved so a caller's list of rules stays readable in ``candidates``.
    """
    bans: list[Ban] = []
    for rule in rules:
        ban = rule if isinstance(rule, Ban) else Ban(*rule)
        if ban not in bans:
            bans.append(ban)
    return tuple(bans)


def _require_aware(moment: datetime, name: str) -> None:
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware local time (e.g. settings.tz)")


def compute(
    parked_at: datetime,
    rules: Iterable[Ban | tuple[int, int, int]] = (),
    permit_max_days: int = 0,
) -> Deadline:
    """Compute the latest legal instant for a car standing at ``parked_at``.

    ``permit_max_days`` is ``settings.permit_max_days`` when the car's permit area matches
    the section it stands on and ``0`` otherwise (D4); the caller decides that, not this
    function. A negative or zero value means "no permit candidate".

    Ties go to the miljöparkering rule: when the 7-day clock ends at the same minute a
    ban starts, naming the street-cleaning ban is the more useful explanation, and both
    give the same deadline.
    """
    _require_aware(parked_at, "parked_at")
    bans = _as_bans(rules)

    for ban in bans:
        if ban_active(ban.day, ban.start_hour, ban.end_hour, parked_at):
            return Deadline(
                parked_at=parked_at,
                state=DeadlineState.ILLEGAL_NOW,
                at=parked_at,
                reason=f"ban active (day {ban.day})",
                kind=KIND_MILJO,
                ban=ban,
            )

    candidates: list[Candidate] = []
    if permit_max_days > 0:
        candidates.append(
            Candidate(
                at=parked_at + timedelta(days=permit_max_days),
                kind=KIND_PERMIT,
                reason=permit_reason(permit_max_days),
            )
        )
    for ban in bans:
        next_start = next_ban_start(ban.day, ban.start_hour, parked_at)
        if next_start is not None:
            candidates.append(
                Candidate(at=next_start, kind=KIND_MILJO, reason=miljo_reason(ban), ban=ban)
            )

    if not candidates:
        return Deadline(
            parked_at=parked_at,
            state=DeadlineState.NO_KNOWN_LIMIT,
            at=None,
            reason=NO_RULE_REASON,
            kind=None,
            ban=None,
        )

    # (instant, miljö-before-permit on a tie) — see the docstring.
    candidates.sort(key=lambda candidate: (candidate.at, candidate.kind != KIND_MILJO))
    best = candidates[0]
    return Deadline(
        parked_at=parked_at,
        state=DeadlineState.OK,
        at=best.at,
        reason=best.reason,
        kind=best.kind,
        ban=best.ban,
        candidates=tuple(candidates),
    )


@dataclass(frozen=True)
class WarningTimes:
    """The two notification instants, or ``None`` when they cannot be sent (§9.6)."""

    chill_at: datetime | None
    critical_at: datetime | None

    @property
    def any(self) -> bool:
        return self.chill_at is not None or self.critical_at is not None


def warn_times(
    deadline: Deadline,
    *,
    not_before: datetime,
    chill_local_time: time = time(18, 0),
    chill_days_before: int = 1,
    critical_hours_before: int = 4,
    critical_earliest_local: time = time(7, 0),
) -> WarningTimes:
    """When to warn about ``deadline``, given that nothing may be sent before ``not_before``.

    ``not_before`` is the parking's ``logged_at`` in production (§9.6): a warning whose
    instant already passed is **dropped, never clamped**, because a notification about a
    moment that has gone is noise (invariant 18). That is what makes a retroactively
    logged parking silent about warnings it slept through, while a deadline that is still
    ahead keeps the warnings it can still deliver.

    The critical warning is ``critical_hours_before`` before the deadline, but never before
    ``critical_earliest_local`` when that lands on the deadline's own calendar day — nobody
    wants a 04:00 push. (Raising ``critical_hours_before`` past the hour floor moves the
    natural instant to the *previous* day, which the floor must not drag forward.) Both
    warnings are wall-clock times in ``deadline``'s zone, so a DST switch cannot move a
    warning by an hour relative to the printed deadline (invariant 12).
    """
    _require_aware(not_before, "not_before")
    if deadline.at is None:
        return WarningTimes(None, None)

    tz = deadline.at.tzinfo
    chill_date: date = deadline.at.date() - timedelta(days=chill_days_before)
    chill_at: datetime | None = datetime.combine(chill_date, chill_local_time, tzinfo=tz)

    critical_at: datetime | None = deadline.at - timedelta(hours=critical_hours_before)
    if critical_at.date() == deadline.at.date():
        earliest = datetime.combine(deadline.at.date(), critical_earliest_local, tzinfo=tz)
        if critical_at < earliest:
            critical_at = earliest

    return WarningTimes(
        chill_at=chill_at if chill_at > not_before else None,
        critical_at=critical_at if critical_at > not_before else None,
    )
