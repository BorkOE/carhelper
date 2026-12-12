"""Parking rules: area-code normalisation, ban windows, Swedish labels.

Everything here is pure — no database, no clock beyond an explicitly passed ``now``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

# The dataset spells the permit code 58 different ways for 40 real codes.
_GK_CODE = re.compile(r"GK[- ]?\s?([A-ZÅÄÖ])\b", re.IGNORECASE)
_BOENDE_CODE = re.compile(r"Boende[- ]?\s?(\d{2})\b", re.IGNORECASE)
_TID = re.compile(r"^(\d{2})(\d{2})\s*-\s*(\d{2})(\d{2})$")

NO_AREA = "Ingen"


class RuleError(ValueError):
    """A dataset value that cannot be turned into a rule."""


def normalize_area_codes(raw: str | None) -> tuple[str, ...]:
    """Turn a raw ``boendeomradekod`` into canonical codes.

    ``"Boende GK-Z & Boende-03"`` -> ``("GK-Z", "Boende-03")``;
    ``"Ingen"`` and unparsable strings -> ``()``. Order is stable (sorted) so a set
    comparison in a test cannot hide a change in order.
    """
    if not raw:
        return ()
    codes = {f"GK-{letter.upper()}" for letter in _GK_CODE.findall(raw)}
    codes.update(f"Boende-{number}" for number in _BOENDE_CODE.findall(raw))
    return tuple(sorted(codes))


def is_unparsed_area_code(raw: str | None) -> bool:
    """True for a real code we failed to read (``Ingen`` is "no code", not a failure)."""
    if not raw or raw.strip() == NO_AREA:
        return False
    return not normalize_area_codes(raw)


def parse_tid(label: str) -> tuple[int, int]:
    """``"0800 - 1200"`` -> ``(8, 12)``, validated."""
    match = _TID.match((label or "").strip())
    if not match:
        raise RuleError(f"unexpected time window {label!r} (expected e.g. '0800 - 1200')")
    start_hour, start_minute, end_hour, end_minute = (int(part) for part in match.groups())
    if start_minute or end_minute:
        raise RuleError(f"time window {label!r} is not on the hour; geo only claims whole hours")
    if not (0 <= start_hour < end_hour <= 24):
        raise RuleError(f"time window {label!r} does not run forward")
    return start_hour, end_hour


def tid_label_for(start_hour: int, end_hour: int) -> str:
    """Canonical window label, matching the dataset's own format: ``0800 - 1200``."""
    return f"{start_hour:02d}00 - {end_hour:02d}00"


@dataclass(frozen=True, order=True)
class Ban:
    """One monthly parking ban: day of month plus a whole-hour window."""

    day: int
    start_hour: int
    end_hour: int

    def label(self) -> str:
        return rule_label(self.day, self.start_hour, self.end_hour)


_WINDOW_IN_TEXT = re.compile(r"klockan\s*(\d{1,2})\.00\s*[-–]\s*(\d{1,2})\.00", re.IGNORECASE)
# "den 11:e" is the usual spelling; gid 3929859 ships "30:e i månaden" without "den".
_DAY_IN_TEXT = re.compile(r"(?:den\s*)?(\d{1,2})\s*:\s*(?:e|a)\b", re.IGNORECASE)


def parse_bans_from_text(text: str, *, fallback: Ban) -> tuple[tuple[Ban, ...], str | None]:
    """Read the ban(s) out of a ``copy_value`` sentence.

    The dataset's own prose is the closest thing to the sign, and two rows encode a
    *pair* of bans for the two sides of the street ("... den 11:e ... södra sidan ...
    den 12:e ... norra sidan") while the ``day``/``tid`` columns only carry the first.
    Reading both from the text is what keeps those two locations honest; the columns
    remain the fallback and a disagreement is returned as a warning.

    A sentence with a time window but **no day of the month** is not a monthly ban at
    all (four rows describe "vardag före sön- och helgdag" instead); it returns an empty
    tuple so the caller can store it without letting it drive a deadline.

    Returns the bans (earliest first) and an optional warning.
    """
    if not text:
        return (fallback,), None
    windows = [(int(start), int(end)) for start, end in _WINDOW_IN_TEXT.findall(text)]
    days = [int(day) for day in _DAY_IN_TEXT.findall(text)]
    valid_windows = [window for window in windows if 0 <= window[0] < window[1] <= 24]
    valid_days = [day for day in days if 1 <= day <= 30]

    if not valid_windows:
        return (fallback,), None
    if not valid_days:
        return (), (
            "rule text has a time window but no day of the month (a weekday rule?); "
            "stored as 'other' and excluded from deadline matching"
        )
    if len(valid_days) != len(valid_windows):
        return (fallback,), (
            f"rule text lists {len(valid_days)} day(s) and {len(valid_windows)} time window(s); "
            "using the day/tid columns"
        )

    bans = tuple(
        dict.fromkeys(
            sorted(
                Ban(day, window[0], window[1])
                for day, window in zip(valid_days, valid_windows, strict=True)
            )
        )
    )
    if fallback not in bans:
        return bans, (
            f"rule text says {[(b.day, b.start_hour, b.end_hour) for b in bans]} but the "
            f"columns say {(fallback.day, fallback.start_hour, fallback.end_hour)}; using the text"
        )
    return bans, None


def ordinal_sv(number: int) -> str:
    """Swedish ordinal for a day of the month: 1:a, 2:a, 3:e … 12:e, 21:a, 22:a, 23:e."""
    if number in (1, 2) or (number % 10 in (1, 2) and number not in (11, 12)):
        return f"{number}:a"
    return f"{number}:e"


def ban_active(day: int, start_hour: int, end_hour: int, now: datetime) -> bool:
    """Is the ban window running at ``now`` (local time)?"""
    return now.day == day and start_hour <= now.hour < end_hour


def next_ban_start(
    day: int, start_hour: int, now: datetime, *, months_ahead: int = 24
) -> datetime | None:
    """First occurrence of this ban strictly after ``now``, in ``now``'s time zone.

    A day-of-month that does not exist in a month (the 30th in February) is skipped,
    so the answer rolls to the next month that has it. Returns ``None`` only if no
    month within ``months_ahead`` contains the day.
    """
    if not (1 <= day <= 31):
        raise RuleError(f"day of month out of range: {day}")
    for offset in range(months_ahead + 1):
        year = now.year + (now.month - 1 + offset) // 12
        month = (now.month - 1 + offset) % 12 + 1
        try:
            candidate = datetime(year, month, day, start_hour, tzinfo=now.tzinfo)
        except ValueError:
            continue
        if candidate > now:
            return candidate
    return None


def days_until(deadline: datetime, now: datetime) -> int:
    """Whole days between two local datetimes, rounded down (for the UI countdown)."""
    return max(0, (deadline.date() - now.date()).days)


def rule_label(day: int, start_hour: int, end_hour: int) -> str:
    """Short label for a chip: ``Miljöparkering 13:e, 08–12``."""
    return f"Miljöparkering {ordinal_sv(day)}, {start_hour:02d}–{end_hour:02d}"


def rule_sentence(day: int, start_hour: int, end_hour: int) -> str:
    """Full sentence in the dataset's own register, for map popups and notifications."""
    return (
        f"Parkering förbjuden klockan {start_hour:02d}.00–{end_hour:02d}.00 "
        f"den {ordinal_sv(day)} i månaden (miljöparkering)."
    )


def format_window(start_hour: int, end_hour: int) -> str:
    return f"{start_hour:02d}–{end_hour:02d}"
