"""Notification channels (§3 D7, §9.6).

A channel sends **one message to one recipient** and raises on failure; the fan-out, the
database rows and the at-most-once claim live in :mod:`carhelper.notifications`. That split
is what lets a failing email be recorded as ``failed`` while the push for the same event
still goes out.

``whatsapp`` is phase 9 (§6.4) and deliberately absent: an interface stub with no
implementation would only invite a half-built channel.
"""

from __future__ import annotations

from dataclasses import dataclass, field


class ChannelError(Exception):
    """Sending failed for this recipient. The message is safe to store and show."""


class ChannelUnavailable(ChannelError):
    """The channel is not configured at all (no VAPID keys, no SMTP host)."""


class ChannelGone(ChannelError):
    """The recipient is permanently gone (404/410 from a push service): prune it."""


@dataclass(frozen=True)
class Message:
    """What the user sees. Built once per (notification, car); personalised per member."""

    title: str
    body: str
    url: str = "/app"
    tag: str = ""

    def as_push_payload(self) -> dict[str, str]:
        return {"title": self.title, "body": self.body, "url": self.url, "tag": self.tag}


@dataclass(frozen=True)
class Delivery:
    channel: str
    user_id: int
    address: str | None
    keys: dict[str, str] = field(default_factory=dict)

    @property
    def dedupe_key(self) -> tuple[str, str]:
        return self.channel, self.address or ""


CHANNEL_WEBPUSH = "webpush"
CHANNEL_EMAIL = "email"

__all__ = [
    "CHANNEL_EMAIL",
    "CHANNEL_WEBPUSH",
    "ChannelError",
    "ChannelGone",
    "ChannelUnavailable",
    "Delivery",
    "Message",
]
