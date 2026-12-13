"""The settings page (§7.1) and the feedback form (§7.6).

Both are "things the user tells the server about themselves", which is why they share a
module; nothing here is about cars.

Everything here is about the *edge* of the app — an address, two toggles and a push
subscription — so the module is small on purpose. The rules that matter:

* a subscription belongs to a user, but the **endpoint** is the identity: re-subscribing a
  shared phone moves it to the account that just logged in, instead of leaving it to notify
  the previous one (that would be a privacy bug, not a convenience);
* "skicka testnotis" answers honestly: 409 when the channel is not set up, 502 when the
  provider refused, 202 when it was handed over — the page prints the difference;
* the form posts work without JavaScript. The push half cannot (a subscription is a browser
  API), so it is the one button on the page that needs JS, and the page says so.
"""

from __future__ import annotations

import logging
from contextlib import closing
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from . import __version__, feedback, notifications, users
from .config import Settings
from .db import connect
from .notify import CHANNEL_EMAIL, CHANNEL_WEBPUSH, ChannelError, ChannelUnavailable
from .notify import email as email_channel
from .notify import webpush as webpush_channel
from .web import api_error, current_user, json_body, render, require_form_csrf

log = logging.getLogger("carhelper.account")

router = APIRouter()

MAX_ENDPOINT_LENGTH = 2000


def _settings(request: Request) -> Settings:
    return request.app.state.settings


def channel_state(settings: Settings) -> dict[str, bool]:
    return {
        CHANNEL_WEBPUSH: webpush_channel.configured(settings),
        CHANNEL_EMAIL: email_channel.configured(settings),
    }


def _page(
    request: Request, *, saved: bool = False, error: str | None = None, status_code: int = 200
) -> Any:
    user = current_user(request)
    settings = _settings(request)
    with closing(connect(settings)) as conn:
        subscriptions = notifications.subscriptions_of(conn, user.id)
    return render(
        request,
        "settings.html",
        status_code=status_code,
        user=user,
        channels=channel_state(settings),
        subscriptions=subscriptions,
        vapid_public_key=settings.vapid_public_key,
        saved=saved,
        error=error,
    )


@router.get("/installningar", response_class=HTMLResponse)
async def settings_page(request: Request, sparad: str | None = None) -> Any:
    return _page(request, saved=sparad == "1")


@router.get("/feedback", response_class=HTMLResponse)
async def feedback_page(request: Request, skickat: str | None = None) -> Any:
    user = current_user(request)
    return render(
        request,
        "feedback.html",
        user=user,
        categories=feedback.CATEGORIES,
        sent=skickat == "1",
    )


@router.post("/feedback")
async def feedback_submit(request: Request) -> Any:
    user = current_user(request)
    form = await request.form()
    require_form_csrf(request, form.get("csrf_token"))
    settings = _settings(request)

    with closing(connect(settings)) as conn:
        try:
            feedback.create(
                conn,
                user_id=user.id,
                body=str(form.get("body") or ""),
                page=str(form.get("page") or "") or None,
                user_agent=request.headers.get("user-agent"),
                app_version=__version__,
                now=datetime.now(UTC),
                category=str(form.get("category") or "") or None,
            )
        except feedback.FeedbackError as exc:
            return render(
                request,
                "feedback.html",
                user=user,
                categories=feedback.CATEGORIES,
                error=str(exc),
                form=dict(form),
                status_code=400,
            )
    log.info("feedback received from %s", user.username)
    return RedirectResponse("/feedback?skickat=1", status_code=303)


@router.post("/api/feedback", status_code=201)
async def feedback_api(request: Request) -> Any:
    user = current_user(request)
    body = await json_body(request)
    with closing(connect(_settings(request))) as conn:
        try:
            item = feedback.create(
                conn,
                user_id=user.id,
                body=str(body.get("body") or ""),
                page=str(body.get("page") or "") or None,
                user_agent=request.headers.get("user-agent"),
                app_version=__version__,
                now=datetime.now(UTC),
                category=str(body.get("category") or "") or None,
            )
        except feedback.FeedbackError as exc:
            return api_error("invalid_feedback", str(exc), 400)
    return JSONResponse(
        {"id": item.id, "category": item.category, "created_at": item.created_at},
        status_code=201,
    )


@router.post("/installningar")
async def save_settings(request: Request) -> Any:
    user = current_user(request)
    form = await request.form()
    require_form_csrf(request, form.get("csrf_token"))

    with closing(connect(_settings(request))) as conn:
        try:
            users.set_contact(
                conn,
                user.id,
                email=str(form.get("email") or "") or None,
                notify_push=form.get("notify_push") in {"1", "on", "true"},
                notify_email=form.get("notify_email") in {"1", "on", "true"},
            )
        except users.UserError as exc:
            return _page(request, error=str(exc), status_code=400)
    return RedirectResponse("/installningar?sparad=1", status_code=303)


@router.post("/api/push/subscribe", status_code=201)
async def push_subscribe(request: Request) -> Any:
    user = current_user(request)
    body = await json_body(request)

    endpoint = body.get("endpoint")
    keys = body.get("keys") if isinstance(body.get("keys"), dict) else {}
    p256dh = (keys or {}).get("p256dh")
    auth = (keys or {}).get("auth")
    if not isinstance(endpoint, str) or not endpoint.startswith(("https://", "http://")):
        return api_error("invalid_endpoint", "Prenumerationen saknar en giltig endpoint.", 400)
    if len(endpoint) > MAX_ENDPOINT_LENGTH:
        return api_error("invalid_endpoint", "Endpoint är för lång.", 400)
    if not isinstance(p256dh, str) or not isinstance(auth, str) or not p256dh or not auth:
        return api_error("invalid_keys", "Prenumerationen saknar nycklar.", 400)

    with closing(connect(_settings(request))) as conn:
        notifications.subscribe(
            conn,
            user_id=user.id,
            endpoint=endpoint,
            p256dh=p256dh,
            auth=auth,
            ua=request.headers.get("user-agent"),
            now=datetime.now(UTC),
        )
    log.info("push subscription stored for %s", user.username)
    return JSONResponse({"ok": True}, status_code=201)


@router.delete("/api/push/subscribe", status_code=204)
async def push_unsubscribe(request: Request) -> Response:
    user = current_user(request)
    body = await json_body(request)
    endpoint = body.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint:
        return api_error("invalid_endpoint", "Prenumerationen saknar en endpoint.", 400)
    with closing(connect(_settings(request))) as conn:
        removed = notifications.unsubscribe(conn, user_id=user.id, endpoint=endpoint)
    if not removed:
        return api_error("unknown_subscription", "Prenumerationen finns inte.", 404)
    return Response(status_code=204)


@router.post("/api/notifications/test", status_code=202)
async def test_notification(request: Request) -> Any:
    user = current_user(request)
    body = await json_body(request)
    channel = body.get("channel")
    if channel not in {CHANNEL_WEBPUSH, CHANNEL_EMAIL}:
        return api_error("invalid_channel", "Kanalen måste vara 'webpush' eller 'email'.", 400)

    settings = _settings(request)
    with closing(connect(settings)) as conn:
        try:
            notifications.send_test(conn, user, channel, settings=settings, now=datetime.now(UTC))
        except ChannelUnavailable as exc:
            return api_error("channel_unavailable", str(exc), 409)
        except ChannelError as exc:
            return api_error("send_failed", str(exc), 502)
    return JSONResponse({"ok": True, "channel": channel}, status_code=202)


__all__ = ["channel_state", "router"]
