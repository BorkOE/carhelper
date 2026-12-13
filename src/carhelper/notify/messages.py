"""The words of the two warnings (§7.5) and the Swedish label for a deadline reason.

The copy is part of the product, so it lives next to nothing else and is asserted by a
test: a push that says "senast i morgon" when the deadline is in three days would be worse
than no push at all.

Deliberately takes scalars rather than a ``parkings.Parking`` — ``parkings`` imports this
module (for the card's reason labels), and a cycle here would be the wrong trade.
"""

from __future__ import annotations

from datetime import datetime

from .. import sv
from ..rules import ordinal_sv
from . import Message

CHILL = "chill"
CRITICAL = "critical"


def reason_label(reason: str) -> str:
    """``miljöparkering 13:e 08–12`` -> capitalised; ``permit 7`` -> ``Boendeparkering 7 dagar``."""
    if reason.startswith("permit "):
        days = reason.split(" ")[1]
        return f"Boendeparkering {days} dagar"
    if reason.startswith("miljöparkering"):
        return "Miljöparkering" + reason[len("miljöparkering") :]
    if reason.startswith("ban active (day "):
        day = reason[len("ban active (day ") :].rstrip(")")
        return f"Miljöparkering {ordinal_sv(int(day))} i månaden"
    if reason == "no rule known":
        return "Ingen känd regel"
    return reason


def place_label(*, lat: float, lon: float, address_label: str | None) -> str:
    """A name for where the car is. Address labels arrive in phase 9; until then, coordinates."""
    if address_label:
        return address_label
    return f"{lat:.5f}, {lon:.5f}"


def build(
    kind: str,
    *,
    car_name: str,
    parking_id: int,
    lat: float,
    lon: float,
    address_label: str | None,
    reason: str,
    deadline_local: datetime,
) -> Message:
    """The chill warning the evening before, and the critical one four hours out."""
    tag = f"parking-{parking_id}-{kind}"

    if kind == CHILL:
        body = (
            f"Bilen står kvar på {place_label(lat=lat, lon=lon, address_label=address_label)}."
            f" Flytta senast i morgon {sv.clock(deadline_local)} ({reason_label(reason)})."
        )
        return Message(title=f"{car_name} står kvar", body=body, tag=tag)

    body = f"Snart dags: flytta bilen inom 4 timmar (senast {sv.clock(deadline_local)})."
    return Message(title=f"Dags att flytta {car_name}", body=body, tag=tag)


__all__ = ["CHILL", "CRITICAL", "build", "place_label", "reason_label"]
