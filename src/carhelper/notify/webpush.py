"""Web Push (VAPID) — pywebpush, with the 404/410 pruning §12 phase 6 asks for.

A push endpoint dies quietly (the browser was uninstalled, the subscription expired), and a
dead endpoint that is never pruned makes every future fan-out slower and noisier. So a
``404``/``410`` answer deletes the subscription row and raises :class:`ChannelGone`; the
delivery is still recorded as failed, because that is what happened.
"""

from __future__ import annotations

import json
import logging
import sqlite3

from pywebpush import WebPushException, webpush

from ..config import Settings
from . import ChannelError, ChannelGone, ChannelUnavailable, Delivery, Message

log = logging.getLogger("carhelper.notify.webpush")

TIMEOUT_SECONDS = 10
GONE_STATUSES = {404, 410}


def configured(settings: Settings) -> bool:
    return bool(settings.vapid_private_key and settings.vapid_public_key and settings.vapid_subject)


def send(
    conn: sqlite3.Connection,
    delivery: Delivery,
    message: Message,
    *,
    settings: Settings,
) -> None:
    if not configured(settings):
        raise ChannelUnavailable("Push är inte konfigurerat på servern (VAPID-nycklar saknas).")
    if not delivery.address:
        raise ChannelUnavailable("Prenumerationen saknar endpoint.")

    subscription = {
        "endpoint": delivery.address,
        "keys": {
            "p256dh": delivery.keys.get("p256dh", ""),
            "auth": delivery.keys.get("auth", ""),
        },
    }
    try:
        webpush(
            subscription_info=subscription,
            data=json.dumps(message.as_push_payload(), ensure_ascii=False),
            vapid_private_key=settings.vapid_private_key,
            vapid_claims={"sub": settings.vapid_subject},
            timeout=TIMEOUT_SECONDS,
        )
    except WebPushException as exc:
        status = _status_of(exc)
        if status in GONE_STATUSES:
            conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (delivery.address,))
            log.info("pruned dead push subscription (%s)", status)
            raise ChannelGone(f"Prenumerationen finns inte längre ({status}).") from exc
        raise ChannelError(f"Push-tjänsten svarade {status or 'fel'}: {exc}") from exc
    except Exception as exc:  # pragma: no cover - network stack surprises
        raise ChannelError(f"Push misslyckades: {exc}") from exc


def _status_of(exc: WebPushException) -> int | None:
    status = getattr(exc, "status_code", None)
    if status is not None:
        return status
    response = getattr(exc, "response", None)
    return getattr(response, "status_code", None)


__all__ = ["configured", "send"]
