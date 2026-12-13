"""Swedish date and time text.

The interface is Swedish and the code is not (PLAN.md hard rules), so every "sön 13 dec
08:00" and every "om 15 tim" is produced here instead of being scattered through templates
and notification copy. Pure functions; the timezone is always supplied explicitly.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, tzinfo

WEEKDAYS = ("mån", "tis", "ons", "tor", "fre", "lör", "sön")
MONTHS = ("jan", "feb", "mar", "apr", "maj", "jun", "jul", "aug", "sep", "okt", "nov", "dec")


def local(moment: datetime, tz: tzinfo) -> datetime:
    return moment.astimezone(tz)


def weekday_short(moment: datetime) -> str:
    return WEEKDAYS[moment.weekday()]


def month_short(moment: datetime) -> str:
    return MONTHS[moment.month - 1]


def clock(moment: datetime) -> str:
    return f"{moment:%H:%M}"


def date_short(moment: datetime) -> str:
    """``13 dec``."""
    return f"{moment.day} {month_short(moment)}"


def datetime_short(moment: datetime) -> str:
    """``sön 13 dec 08:00`` — the shape every deadline in the UI uses."""
    return f"{weekday_short(moment)} {date_short(moment)} {clock(moment)}"


def datetime_with_year(moment: datetime) -> str:
    return f"{datetime_short(moment)} {moment.year}"


def day_relative(moment: datetime, now: datetime) -> str:
    """``i går`` / ``i dag`` / ``i morgon`` / ``tis 15 dec`` — for "senast flyttad"."""
    days = (moment.date() - now.date()).days
    if days == 0:
        return "i dag"
    if days == -1:
        return "i går"
    if days == 1:
        return "i morgon"
    return f"{weekday_short(moment)} {date_short(moment)}"


def countdown(target: datetime, now: datetime) -> str | None:
    """``om 15 tim`` / ``om 3 dagar``, or ``None`` when the moment has passed."""
    seconds = (target - now).total_seconds()
    if seconds <= 0:
        return None
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"om {max(1, minutes)} min"
    hours = int(seconds // 3600)
    if hours < 24:
        return f"om {hours} tim"
    days = int(seconds // 86400)
    return f"om {days} dag{'ar' if days != 1 else ''}"


def age_in_words(hours: float) -> str:
    """``3 timmar`` / ``2 dygn`` for staleness lines."""
    if hours < 24:
        whole = max(1, int(hours))
        return f"{whole} timme" if whole == 1 else f"{whole} timmar"
    days = int(hours // 24)
    return f"{days} dygn" if days > 1 else "1 dygn"


def date_from(moment: datetime, days: int) -> date:
    return (moment + timedelta(days=days)).date()


__all__ = [
    "MONTHS",
    "WEEKDAYS",
    "age_in_words",
    "clock",
    "countdown",
    "date_from",
    "date_short",
    "datetime_short",
    "datetime_with_year",
    "day_relative",
    "local",
    "month_short",
    "weekday_short",
]
