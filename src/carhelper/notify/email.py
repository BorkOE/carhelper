"""Email (standard library only, §12 phase 6).

``smtplib`` + ``email.message`` with STARTTLS and per-recipient failure isolation — the
caller catches :class:`ChannelError` and records it, so one bad address never stops the other
member's push.

The subject is the push title and the body is the push body plus a link, so the two channels
say the same thing.
"""

from __future__ import annotations

import logging
import smtplib
import sqlite3
from email.message import EmailMessage

from ..config import Settings
from . import ChannelError, ChannelUnavailable, Delivery, Message

log = logging.getLogger("carhelper.notify.email")

TIMEOUT_SECONDS = 15


def configured(settings: Settings) -> bool:
    return bool(settings.smtp_host and settings.smtp_from)


def send(
    conn: sqlite3.Connection,
    delivery: Delivery,
    message: Message,
    *,
    settings: Settings,
) -> None:
    if not configured(settings):
        raise ChannelUnavailable("E-post är inte konfigurerat på servern.")
    if not delivery.address:
        raise ChannelUnavailable("Användaren saknar e-postadress.")

    mail = EmailMessage()
    mail["Subject"] = message.title
    mail["From"] = settings.smtp_from or ""
    mail["To"] = delivery.address
    body = message.body
    if settings.public_base_url:
        body += f"\n\n{settings.public_base_url.rstrip('/')}{message.url}"
    mail.set_content(body)

    try:
        with smtplib.SMTP(
            settings.smtp_host or "", settings.smtp_port, timeout=TIMEOUT_SECONDS
        ) as smtp:
            if settings.smtp_starttls:
                smtp.starttls()
            if settings.smtp_user and settings.smtp_password:
                smtp.login(settings.smtp_user, settings.smtp_password)
            smtp.send_message(mail)
    except (OSError, smtplib.SMTPException) as exc:
        raise ChannelError(f"E-post misslyckades: {exc}") from exc


__all__ = ["configured", "send"]
