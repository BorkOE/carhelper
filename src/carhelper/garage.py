"""Cars in the browser and over JSON: the picker, the settings page, invites (phase 4).

Two surfaces, one data layer:

* **pages** — server-rendered forms (no JavaScript needed to create a car, edit it, invite
  somebody or leave), because these screens are the fallback when the map's JS does not run;
* **JSON** — §10's contract, used by the tests and by whatever phase 5 needs.

Authorisation is invariant 20 in three lines: every car route goes through
``web.car_for_member`` (404 for strangers) or ``web.car_for_owner`` (404 stranger, 403
member, admin passes), so no handler has to remember the rule.
"""

from __future__ import annotations

import json
import logging
from contextlib import closing
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import cars, geo, invites, members, notifications, parkings, shares, sv
from .config import Settings
from .db import connect, utc_iso
from .users import User
from .web import (
    api_error,
    car_for_member,
    car_for_owner,
    current_user,
    json_body,
    render,
    require_form_csrf,
)

log = logging.getLogger("carhelper.garage")

router = APIRouter()

CAR_COOKIE = "car"
CAR_COOKIE_MAX_AGE = 365 * 24 * 3600

# The map layer's colour scheme mirrors Malmö's own map (§7.3): the window is the key.
WINDOW_COLOURS = {(8, 12): "#2f8f4e", (12, 16): "#2b6cb0", (18, 22): "#b3261e"}

# The car's own boendeparkering. Violet on purpose: none of the three ban colours can be
# confused with it, and it reads as a zone rather than a rule.
ZONE_COLOUR = "#7c3aed"


# --- helpers ------------------------------------------------------------------------


def _settings(request: Request) -> Settings:
    return request.app.state.settings


def _now() -> datetime:
    return datetime.now(UTC)


def _remember_car(response: Response, car_id: int, settings: Settings) -> None:
    response.set_cookie(
        CAR_COOKIE,
        str(car_id),
        max_age=CAR_COOKIE_MAX_AGE,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/",
    )


def car_json(summary: cars.CarSummary) -> dict[str, Any]:
    return {
        "id": summary.car.id,
        "name": summary.car.name,
        "plate": summary.car.plate,
        "permit_area": summary.car.permit_area,
        "permit_max_days": summary.car.permit_max_days,
        "role": summary.role,
        "open_parking_id": summary.open_parking_id,
        "archived": summary.car.is_archived,
    }


def member_json(member: cars.Member) -> dict[str, Any]:
    return {
        "user_id": member.user_id,
        "username": member.username,
        "display_name": member.display_name,
        "role": member.role,
        "disabled": member.is_disabled,
    }


def invite_url(request: Request, token: str) -> str:
    return f"{str(request.base_url).rstrip('/')}/inbjudan/{token}"


def share_url(request: Request, token: str) -> str:
    return f"{str(request.base_url).rstrip('/')}/share/{token}"


def _share_rows(conn, car_id: int, settings: Settings, now: datetime) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for share in shares.list_for_car(conn, car_id):
        if share.revoked_at is not None:
            continue
        expired = share.expires_at is not None and datetime.fromisoformat(share.expires_at) <= now
        rows.append(
            {
                "id": share.id,
                "created_label": sv.datetime_short(
                    datetime.fromisoformat(share.created_at).astimezone(settings.tz)
                ),
                "expires_label": (
                    "Tills vidare"
                    if share.expires_at is None
                    else sv.datetime_short(
                        datetime.fromisoformat(share.expires_at).astimezone(settings.tz)
                    )
                ),
                "active": not expired,
            }
        )
    return rows


def _car_page(
    request: Request,
    car: cars.Car,
    user: User,
    *,
    status_code: int = 200,
    error: str | None = None,
    notice: str | None = None,
    invite_link: str | None = None,
    share_link: str | None = None,
) -> Any:
    settings = _settings(request)
    now = _now()
    with closing(connect(settings)) as conn:
        everyone = cars.members(conn, car.id)
        role = cars.role_of(conn, car.id, user.id)
        share_rows = _share_rows(conn, car.id, settings, now)
    can_manage = role == cars.ROLE_OWNER or user.is_admin
    response = render(
        request,
        "car.html",
        car=car,
        role=role or cars.ROLE_MEMBER,
        can_manage=can_manage,
        members=everyone,
        shares=share_rows,
        error=error,
        notice=notice,
        invite_link=invite_link,
        share_link=share_link,
        status_code=status_code,
    )
    if status_code == 200:
        _remember_car(response, car.id, _settings(request))
    return response


def _is_member_form(conn, car_id: int, user_id: int) -> bool:
    return cars.role_of(conn, car_id, user_id) is not None


# --- pages --------------------------------------------------------------------------


@router.get("/bilar", response_class=HTMLResponse)
async def garage_page(request: Request) -> Any:
    user = current_user(request)
    with closing(connect(_settings(request))) as conn:
        summaries = cars.list_for_user(conn, user.id, include_archived=True)
    return render(request, "garage.html", user=user, cars=summaries)


@router.post("/bilar")
async def create_car_page(request: Request) -> Any:
    user = current_user(request)
    form = await request.form()
    require_form_csrf(request, form.get("csrf_token"))

    with closing(connect(_settings(request))) as conn:
        try:
            car = cars.create(
                conn,
                name=str(form.get("name") or ""),
                owner_id=user.id,
                now=_now(),
                plate=str(form.get("plate") or "") or None,
                permit_area=str(form.get("permit_area") or "") or None,
                permit_max_days=str(form.get("permit_max_days") or "") or None,
            )
        except cars.CarError as exc:
            summaries = cars.list_for_user(conn, user.id, include_archived=True)
            return render(
                request,
                "garage.html",
                user=user,
                cars=summaries,
                error=str(exc),
                form=dict(form),
                status_code=400,
            )
    response = RedirectResponse(f"/bilar/{car.id}", status_code=303)
    _remember_car(response, car.id, _settings(request))
    return response


@router.get("/bilar/{car_id}", response_class=HTMLResponse)
async def car_page(request: Request, car_id: int) -> Any:
    user = current_user(request)
    with closing(connect(_settings(request))) as conn:
        car = car_for_member(conn, car_id, user)
    return _car_page(request, car, user)


@router.post("/bilar/{car_id}")
async def update_car_page(request: Request, car_id: int) -> Any:
    user = current_user(request)
    form = await request.form()
    require_form_csrf(request, form.get("csrf_token"))

    with closing(connect(_settings(request))) as conn:
        car = car_for_owner(conn, car_id, user)
        try:
            car = cars.update(
                conn,
                car.id,
                name=str(form.get("name") or ""),
                plate=str(form.get("plate") or ""),
                permit_area=str(form.get("permit_area") or ""),
                permit_max_days=str(form.get("permit_max_days") or ""),
            )
        except cars.CarError as exc:
            return _car_page(request, car, user, status_code=400, error=str(exc))
    return _car_page(request, car, user, notice="Sparat.")


@router.post("/bilar/{car_id}/inbjudan")
async def create_invite_page(request: Request, car_id: int) -> Any:
    user = current_user(request)
    form = await request.form()
    require_form_csrf(request, form.get("csrf_token"))

    with closing(connect(_settings(request))) as conn:
        car = car_for_owner(conn, car_id, user)
        token, _invite = invites.create(conn, car.id, created_by=user.id, now=_now())
    # Rendered, not redirected: the token must not end up in a URL, a log line or history.
    return _car_page(
        request,
        car,
        user,
        notice="Länken visas bara nu — kopiera den och skicka den till personen.",
        invite_link=invite_url(request, token),
    )


@router.post("/bilar/{car_id}/dela")
async def create_share_page(request: Request, car_id: int) -> Any:
    user = current_user(request)
    form = await request.form()
    require_form_csrf(request, form.get("csrf_token"))
    raw_days = str(form.get("days") or "").strip()
    if raw_days == "":
        days: int | None = None
    else:
        try:
            days = int(raw_days)
        except ValueError:
            days = -1

    settings = _settings(request)
    with closing(connect(settings)) as conn:
        car = car_for_member(conn, car_id, user)
        try:
            token, _share = shares.create_days(
                conn, car.id, created_by=user.id, now=_now(), days=days
            )
        except ValueError as exc:
            return _car_page(request, car, user, status_code=400, error=str(exc))
    return _car_page(
        request,
        car,
        user,
        notice="Länken visas bara nu — kopiera den och skicka den.",
        share_link=share_url(request, token),
    )


@router.post("/bilar/{car_id}/dela/{share_id}/ta-bort")
async def revoke_share_page(request: Request, car_id: int, share_id: int) -> Any:
    user = current_user(request)
    form = await request.form()
    require_form_csrf(request, form.get("csrf_token"))
    settings = _settings(request)
    with closing(connect(settings)) as conn:
        car = car_for_member(conn, car_id, user)
        shares.revoke(conn, share_id, car_id=car.id, now=_now())
    return _car_page(request, car, user, notice="Länken är borttagen.")


@router.post("/bilar/{car_id}/medlemmar/{user_id}/ta-bort")
async def remove_member_page(request: Request, car_id: int, user_id: int) -> Any:
    actor = current_user(request)
    form = await request.form()
    require_form_csrf(request, form.get("csrf_token"))

    with closing(connect(_settings(request))) as conn:
        car = car_for_owner(conn, car_id, actor)
        try:
            members.revoke(conn, car.id, user_id, actor_id=actor.id, now=_now())
        except members.MemberError as exc:
            return _car_page(request, car, actor, status_code=409, error=str(exc))
    return _car_page(request, car, actor, notice="Medlemmen är borttagen.")


@router.post("/bilar/{car_id}/agare")
async def transfer_owner_page(request: Request, car_id: int) -> Any:
    actor = current_user(request)
    form = await request.form()
    require_form_csrf(request, form.get("csrf_token"))
    try:
        new_owner_id = int(str(form.get("user_id") or ""))
    except ValueError:
        new_owner_id = 0

    with closing(connect(_settings(request))) as conn:
        car = car_for_owner(conn, car_id, actor)
        try:
            members.transfer_owner(conn, car.id, new_owner_id, actor_id=actor.id, now=_now())
        except members.MemberError as exc:
            return _car_page(request, car, actor, status_code=409, error=str(exc))
    return _car_page(request, car, actor, notice="Ägaren är bytt.")


@router.post("/bilar/{car_id}/arkivera")
async def archive_car_page(request: Request, car_id: int) -> Any:
    actor = current_user(request)
    form = await request.form()
    require_form_csrf(request, form.get("csrf_token"))

    with closing(connect(_settings(request))) as conn:
        car = car_for_owner(conn, car_id, actor)
        cars.archive(conn, car.id, now=_now())
    response = RedirectResponse("/bilar", status_code=303)
    response.delete_cookie(CAR_COOKIE, path="/")
    return response


@router.post("/bilar/{car_id}/lamna")
async def leave_car_page(request: Request, car_id: int) -> Any:
    """A member leaves; the owner cannot leave until somebody else owns the car."""
    actor = current_user(request)
    form = await request.form()
    require_form_csrf(request, form.get("csrf_token"))

    with closing(connect(_settings(request))) as conn:
        car = car_for_member(conn, car_id, actor)
        try:
            members.revoke(conn, car.id, actor.id, actor_id=actor.id, now=_now())
        except members.MemberError as exc:
            return _car_page(request, car, actor, status_code=409, error=str(exc))
    return RedirectResponse("/bilar", status_code=303)


@router.get("/inbjudan/{token}", response_class=HTMLResponse)
async def invite_page(request: Request, token: str) -> Any:
    user = current_user(request)
    now = _now()
    with closing(connect(_settings(request))) as conn:
        invite = invites.find(conn, token)
        car = cars.get(conn, invite.car_id) if invite else None
        still_there = bool(invite and car)
        usable = bool(still_there and invite and invites.is_usable(invite, now=now))
        already = bool(car and _is_member_form(conn, car.id, user.id))
        inviter = None
        if invite and invite.created_by:
            row = conn.execute(
                "SELECT display_name FROM users WHERE id = ?", (invite.created_by,)
            ).fetchone()
            inviter = row["display_name"] if row else None
    return render(
        request,
        "invite.html",
        car=car,
        inviter=inviter,
        token=token,
        usable=usable,
        already_member=already,
        accepted=bool(invite and invite.accepted_by == user.id),
        status_code=200 if (invite and car) else 410,
    )


@router.post("/inbjudan/{token}")
async def accept_invite_page(request: Request, token: str) -> Any:
    user = current_user(request)
    form = await request.form()
    require_form_csrf(request, form.get("csrf_token"))

    with closing(connect(_settings(request))) as conn:
        outcome, invite = invites.accept(conn, token, user_id=user.id, now=_now())
    if outcome is invites.AcceptOutcome.GONE:
        return RedirectResponse("/bilar?inbjudan=ogiltig", status_code=303)
    response = RedirectResponse("/app", status_code=303)
    if invite is not None:
        _remember_car(response, invite.car_id, _settings(request))
    return response


# --- JSON API (§10) -----------------------------------------------------------------


@router.get("/api/cars")
async def list_cars(request: Request) -> Any:
    user = current_user(request)
    with closing(connect(_settings(request))) as conn:
        summaries = cars.list_for_user(conn, user.id)
    return JSONResponse([car_json(summary) for summary in summaries])


@router.post("/api/cars", status_code=201)
async def create_car(request: Request) -> Any:
    user = current_user(request)
    data = await json_body(request)
    with closing(connect(_settings(request))) as conn:
        try:
            car = cars.create(
                conn,
                name=str(data.get("name") or ""),
                owner_id=user.id,
                now=_now(),
                plate=data.get("plate"),
                permit_area=data.get("permit_area"),
                permit_max_days=data.get("permit_max_days"),
            )
        except cars.CarError as exc:
            return api_error("invalid_car", str(exc), 400)
        summary = cars.CarSummary(car=car, role=cars.ROLE_OWNER)
    return JSONResponse(car_json(summary), status_code=201)


@router.get("/api/cars/{car_id}/state")
async def car_state(request: Request, car_id: int) -> Any:
    """Car + open parking + deadline + rule snapshot + the card (§10, filled in by phase 5)."""
    user = current_user(request)
    settings = _settings(request)
    now = datetime.now(UTC)
    with closing(connect(settings)) as conn:
        car = car_for_member(conn, car_id, user)
        payload = _state_json(conn, car, user, now=now, settings=settings)
    return JSONResponse(payload)


@router.patch("/api/cars/{car_id}")
async def patch_car(request: Request, car_id: int) -> Any:
    user = current_user(request)
    data = await json_body(request)
    with closing(connect(_settings(request))) as conn:
        car = car_for_owner(conn, car_id, user)
        try:
            updated = cars.update(
                conn,
                car.id,
                name=data.get("name"),
                plate=data.get("plate"),
                permit_area=data.get("permit_area"),
                permit_max_days=data.get("permit_max_days"),
            )
        except cars.CarError as exc:
            return api_error("invalid_car", str(exc), 400)
        role = cars.role_of(conn, updated.id, user.id) or cars.ROLE_OWNER
        summary = cars.CarSummary(car=updated, role=role)
    return JSONResponse(car_json(summary))


@router.post("/api/cars/{car_id}/archive", status_code=204)
async def archive_car(request: Request, car_id: int) -> Response:
    user = current_user(request)
    with closing(connect(_settings(request))) as conn:
        car = car_for_owner(conn, car_id, user)
        cars.archive(conn, car.id, now=_now())
    return Response(status_code=204)


@router.post("/api/cars/{car_id}/invites", status_code=201)
async def create_invite(request: Request, car_id: int) -> Any:
    user = current_user(request)
    data = await json_body(request)
    role = str(data.get("role") or cars.ROLE_MEMBER)
    with closing(connect(_settings(request))) as conn:
        car = car_for_owner(conn, car_id, user)
        try:
            token, invite = invites.create(conn, car.id, created_by=user.id, now=_now(), role=role)
        except members.MemberError as exc:
            return api_error("invalid_role", str(exc), 400)
    return JSONResponse(
        {
            "token": token,
            "url": invite_url(request, token),
            "role": invite.role,
            "expires_at": invite.expires_at,
            "car_id": car.id,
        },
        status_code=201,
        headers={"Cache-Control": "no-store"},
    )


@router.post("/api/invites/{token}/accept")
async def accept_invite(request: Request, token: str) -> Any:
    user = current_user(request)
    with closing(connect(_settings(request))) as conn:
        outcome, invite = invites.accept(conn, token, user_id=user.id, now=_now())
        if outcome is invites.AcceptOutcome.GONE:
            return api_error("invite_gone", "Länken är redan använd eller har gått ut.", 410)
        if outcome is invites.AcceptOutcome.ALREADY_MEMBER:
            return api_error("already_member", "Du är redan med i den här bilen.", 409)
        assert invite is not None
        car = cars.get(conn, invite.car_id)
        role = cars.role_of(conn, invite.car_id, user.id)
    assert car is not None
    return JSONResponse(
        {"car": car_json(cars.CarSummary(car=car, role=role or cars.ROLE_MEMBER))},
        status_code=200,
    )


@router.delete("/api/cars/{car_id}/members/{user_id}", status_code=204)
async def remove_member(request: Request, car_id: int, user_id: int) -> Response:
    actor = current_user(request)
    with closing(connect(_settings(request))) as conn:
        if actor.id == user_id:
            car = car_for_member(conn, car_id, actor)  # leaving needs only membership
        else:
            car = car_for_owner(conn, car_id, actor)
        try:
            members.revoke(conn, car.id, user_id, actor_id=actor.id, now=_now())
        except members.NotAMember as exc:
            return api_error("not_found", str(exc), 404)
        except members.LastOwner as exc:
            return api_error("last_owner", str(exc), 409)
    return Response(status_code=204)


@router.post("/api/cars/{car_id}/owner")
async def transfer_owner(request: Request, car_id: int) -> Any:
    """Hand the car to another member (§15: §10 had no route for a role change)."""
    actor = current_user(request)
    data = await json_body(request)
    raw_owner = data.get("user_id")
    if raw_owner is None or isinstance(raw_owner, bool):
        return api_error("invalid_body", "Ange user_id.", 422)
    try:
        new_owner_id = int(raw_owner)
    except (TypeError, ValueError):
        return api_error("invalid_body", "Ange user_id.", 422)
    with closing(connect(_settings(request))) as conn:
        car = car_for_owner(conn, car_id, actor)
        try:
            members.transfer_owner(conn, car.id, new_owner_id, actor_id=actor.id, now=_now())
        except members.MemberError as exc:
            return api_error("invalid_member", str(exc), 409)
        summary = cars.CarSummary(
            car=car, role=cars.role_of(conn, car.id, actor.id) or cars.ROLE_MEMBER
        )
    return JSONResponse(car_json(summary))


# --- the app screen (§7.3) ----------------------------------------------------------


def _dataset_age_hours(conn: Any) -> float | None:
    """Hours since the source was last polled — an unchanged poll is still a confirmation."""
    row = conn.execute("SELECT MAX(checked_at) AS ts FROM dataset_meta").fetchone()
    if row is None or not row["ts"]:
        return None
    fetched = datetime.fromisoformat(row["ts"])
    if fetched.tzinfo is None:
        fetched = fetched.replace(tzinfo=UTC)
    return (datetime.now(UTC) - fetched).total_seconds() / 3600


def _as_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    return float(value)


def _parse_parked_at(raw: Any, settings: Settings, *, now: datetime) -> datetime:
    """``datetime-local`` sends a naive local wall clock; an offset is taken as given."""
    if raw in (None, ""):
        return now
    text = str(raw).strip().replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise parkings.ParkingError("Tiden kunde inte läsas.") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=settings.tz)
    return moment.astimezone(UTC)


def _card_json(card: parkings.Card) -> dict[str, Any]:
    return {
        "kind": card.kind,
        "tone": card.tone,
        "headline": card.headline,
        "detail": card.detail,
        "countdown": card.countdown,
        "chips": list(card.chips),
        "staleness": card.staleness,
        "data_age": card.data_age,
    }


def _rules_json(rules: list[parkings.RuleRow]) -> list[dict[str, Any]]:
    return [
        {
            "kind": rule.kind,
            "rule_gid": rule.rule_gid,
            "distance_m": rule.distance_m,
            "detail": rule.detail,
            "confirmed": rule.confirmed,
        }
        for rule in rules
    ]


def _state_json(
    conn: Any, car: cars.Car, user: User, *, now: datetime, settings: Settings
) -> dict[str, Any]:
    """The payload behind both ``GET /api/cars/{id}/state`` and the rendered card."""
    parking = parkings.open_parking(conn, car.id)
    rules = parkings.rules_of(conn, parking.id) if parking else []
    card = parkings.describe(
        parking,
        car=car,
        rules=rules,
        now=now,
        settings=settings,
        dataset_age_hours=_dataset_age_hours(conn),
    )
    event = parkings.last_event(conn, car.id)
    return {
        "car": {
            "id": car.id,
            "name": car.name,
            "plate": car.plate,
            "permit_area": car.permit_area,
            "permit_max_days": car.permit_max_days,
            "archived": car.is_archived,
        },
        "role": cars.role_of(conn, car.id, user.id),
        "open_parking": parking.as_json(tz=settings.tz) if parking else None,
        "deadline": (
            {
                "at": parking.deadline_at,
                "state": parking.deadline_state,
                "reason": parking.deadline_reason,
                "confidence": parking.deadline_confidence,
                "at_local": sv.datetime_short(parking.deadline.astimezone(settings.tz))
                if parking.deadline
                else None,
            }
            if parking
            else None
        ),
        "rules": _rules_json(rules),
        "card": _card_json(card),
        "last_event": (
            {"kind": event["kind"], "at": event["at"], "user": event["user_name"]}
            if event
            else None
        ),
        "server_time": now.isoformat(timespec="seconds"),
    }


@router.get("/app", response_class=HTMLResponse)
async def app_page(request: Request, loggad: str | None = None) -> Any:
    user = current_user(request)
    settings = _settings(request)
    now = datetime.now(UTC)
    with closing(connect(settings)) as conn:
        summaries = cars.list_for_user(conn, user.id)
        car = cars.selected(conn, user.id, request.cookies.get(CAR_COOKIE))
        role = cars.role_of(conn, car.id, user.id) if car else None
        parking = None
        rules: list[parkings.RuleRow] = []
        card = None
        age = None
        parked_label = parked_by = None
        if car is not None:
            parking = parkings.open_parking(conn, car.id)
            rules = parkings.rules_of(conn, parking.id) if parking else []
            age = _dataset_age_hours(conn)
            card = parkings.describe(
                parking, car=car, rules=rules, now=now, settings=settings, dataset_age_hours=age
            )
            if parking is not None:
                local_parked = parking.parked.astimezone(settings.tz)
                local_now = now.astimezone(settings.tz)
                parked_label = (
                    f"{sv.day_relative(local_parked, local_now)} {sv.clock(local_parked)}"
                )
                row = conn.execute(
                    "SELECT display_name FROM users WHERE id = ?", (parking.logged_by,)
                ).fetchone()
                parked_by = row["display_name"] if row else None

    map_config = {
        "carId": car.id if car else None,
        "lat": parking.lat if parking else None,
        "lon": parking.lon if parking else None,
        "permitArea": car.permit_area if car else None,
        "openParkedAt": (
            sv.datetime_short(parking.parked.astimezone(settings.tz)) if parking else None
        ),
        "tileUrl": settings.map_tile_url,
        "attribution": settings.map_attribution,
        "geoConfirmRadiusM": settings.geo_confirm_same_curb_m,
        "gpsSampleSeconds": settings.gps_sample_seconds,
        "gpsMinSamples": settings.gps_min_samples,
        "gpsMaxAccuracyM": settings.gps_max_accuracy_m,
    }
    response = render(
        request,
        "app.html",
        user=user,
        cars=summaries,
        car=car,
        role=role,
        parking=parking,
        rules=rules,
        card=card,
        map_config=map_config,
        just_logged=bool(loggad),
        now=now,
        dataset_age_hours=age,
        parked_label=parked_label,
        parked_by=parked_by,
    )
    if car is not None:
        _remember_car(response, car.id, settings)
    return response


@router.post("/app/avsluta")
async def end_parking_page(request: Request) -> Any:
    """End the open parking without logging a new position.

    Has no button on ``/app`` any more — the user asked for the "Bilen har flyttats" control
    to go (todo.md) — but the route stays as the server-side action a future control or a
    script can post to, and the tests exercise it.
    """
    user = current_user(request)
    form = await request.form()
    require_form_csrf(request, form.get("csrf_token"))
    settings = _settings(request)
    now = datetime.now(UTC)

    with closing(connect(settings)) as conn:
        car = cars.selected(conn, user.id, request.cookies.get(CAR_COOKIE))
        if car is None:
            return RedirectResponse("/bilar", status_code=303)
        car_for_member(conn, car.id, user)
        parking = parkings.open_parking(conn, car.id)
        if parking is not None:
            parkings.end_parking(conn, parking.id, user_id=user.id, reason="moved", now=now)
    return RedirectResponse("/app", status_code=303)


@router.get("/historik", response_class=HTMLResponse)
async def history_page(request: Request, rattad: str | None = None) -> Any:
    user = current_user(request)
    settings = _settings(request)
    now = datetime.now(UTC)
    with closing(connect(settings)) as conn:
        car = cars.selected(conn, user.id, request.cookies.get(CAR_COOKIE))
        rows = parkings.history(conn, car.id, limit=100) if car else []
        missed = notifications.missed(conn, [row["id"] for row in rows]) if rows else set()
        corrected = parkings.corrected_ids(conn, [row["id"] for row in rows]) if rows else set()
        role = cars.role_of(conn, car.id, user.id) if car else None
        can_correct = bool(user.is_admin or role == cars.ROLE_OWNER)

    entries = []
    for row in rows:
        parked = datetime.fromisoformat(row["parked_at"])
        ended = datetime.fromisoformat(row["ended_at"]) if row["ended_at"] else None
        deadline = datetime.fromisoformat(row["deadline_at"]) if row["deadline_at"] else None
        duration_hours = ((ended or now) - parked).total_seconds() / 3600
        entries.append(
            {
                "id": row["id"],
                "parked": sv.datetime_short(parked.astimezone(settings.tz)),
                "author": row["author_name"],
                "deadline": sv.datetime_short(deadline.astimezone(settings.tz))
                if deadline
                else None,
                "state": row["deadline_state"],
                "reason": row["deadline_reason"],
                "retro": row["time_source"] == "user",
                "pinned": row["position_source"] == "pin",
                "ended_reason": row["ended_reason"],
                "duration": sv.age_in_words(duration_hours),
                "open": row["ended_at"] is None,
                "late": bool(deadline) and deadline < (ended or now),
                "missed": row["id"] in missed,
                "corrected": row["id"] in corrected,
                "parked_input": datetime.fromisoformat(row["parked_at"])
                .astimezone(settings.tz)
                .strftime("%Y-%m-%dT%H:%M"),
                "deadline_input": deadline.astimezone(settings.tz).strftime("%Y-%m-%dT%H:%M")
                if deadline
                else "",
            }
        )
    return render(
        request,
        "history.html",
        user=user,
        car=car,
        entries=entries,
        can_correct=can_correct,
        rattad=str(rattad or ""),
    )


@router.post("/historik/{parking_id}/rattelse")
async def correct_parking_page(request: Request, parking_id: int) -> Any:
    """The escape hatch, as a form (§7.7). Owner of the car or admin."""
    actor = current_user(request)
    settings = _settings(request)
    form = await request.form()
    require_form_csrf(request, form.get("csrf_token"))
    now = _now()

    with closing(connect(settings)) as conn:
        parking = parkings.get(conn, parking_id)
        if parking is None:
            raise StarletteHTTPException(status_code=404, detail="Parkeringen finns inte.")
        car_for_owner(conn, parking.car_id, actor)
        try:
            parkings.correct(
                conn,
                parking_id,
                actor_id=actor.id,
                now=now,
                comment=str(form.get("comment") or ""),
                settings=settings,
                parked_at=_parse_parked_at(form.get("parked_at"), settings, now=now),
                lat=_as_float(form.get("lat")),
                lon=_as_float(form.get("lon")),
                deadline_at=_parse_parked_at(form.get("deadline_at"), settings, now=now)
                if form.get("deadline_at")
                else None,
            )
        except parkings.AfterNextParking as exc:
            raise StarletteHTTPException(status_code=409, detail=str(exc)) from exc
        except parkings.ParkingError as exc:
            raise StarletteHTTPException(status_code=409, detail=str(exc)) from exc
    return RedirectResponse("/historik?rattad=1", status_code=303)


@router.post("/api/parkings/{parking_id}/correct")
async def correct_parking(request: Request, parking_id: int) -> Any:
    actor = current_user(request)
    settings = _settings(request)
    body = await json_body(request)
    now = _now()

    with closing(connect(settings)) as conn:
        parking = parkings.get(conn, parking_id)
        if parking is None:
            return api_error("not_found", "Parkeringen finns inte.", 404)
        car_for_owner(conn, parking.car_id, actor)
        try:
            updated = parkings.correct(
                conn,
                parking_id,
                actor_id=actor.id,
                now=now,
                comment=str(body.get("comment") or ""),
                settings=settings,
                parked_at=_parse_parked_at(body.get("parked_at"), settings, now=now)
                if body.get("parked_at")
                else None,
                lat=_as_float(body.get("lat")),
                lon=_as_float(body.get("lon")),
                deadline_at=_parse_parked_at(body.get("deadline_at"), settings, now=now)
                if body.get("deadline_at")
                else None,
                section_gid=int(body["section_gid"]) if body.get("section_gid") else None,
                chosen_gids=tuple(int(gid) for gid in body.get("chosen_gids") or ()),
            )
        except parkings.BeforeOpenParking as exc:
            return JSONResponse(
                {
                    "error": {"code": "before_previous_parking", "message": str(exc)},
                    "parked_at": utc_iso(exc.parked_at),
                    "previous_parked_at": utc_iso(exc.open_parked_at),
                },
                status_code=409,
            )
        except parkings.AfterNextParking as exc:
            return JSONResponse(
                {
                    "error": {"code": "after_next_parking", "message": str(exc)},
                    "following_parked_at": utc_iso(exc.following),
                },
                status_code=409,
            )
        except parkings.ParkingError as exc:
            return api_error("invalid_correction", str(exc), 422)
    return JSONResponse(updated.as_json(tz=settings.tz))


# --- the map's data (§7.3) ----------------------------------------------------------


@router.get("/api/cars/{car_id}/rules/nearby")
async def rules_nearby(request: Request, car_id: int, lat: float, lon: float) -> Any:
    """Candidates for the kerb question (§7.4 step 5)."""
    user = current_user(request)
    settings = _settings(request)
    now = datetime.now(settings.tz)  # local: rule windows are wall-clock times
    with closing(connect(settings)) as conn:
        car = car_for_member(conn, car_id, user)
        near = geo.nearby(
            conn,
            lon,
            lat,
            miljo_radius_m=settings.geo_miljo_radius_m,
            section_radius_m=settings.geo_section_radius_m,
            now=now,
        )
        in_permit, matched_section = parkings.detect_permit(near, car)
    return JSONResponse(
        {
            "miljo": [
                {
                    "gid": hit.gid,
                    "distance_m": hit.distance_m,
                    "day": hit.day,
                    "tid": hit.tid_label,
                    "text": hit.text,
                    "next_ban": hit.next_ban.isoformat(timespec="minutes")
                    if hit.next_ban
                    else None,
                    "colour": WINDOW_COLOURS.get((hit.start_hour, hit.end_hour), "#62675c"),
                }
                for hit in near.miljo
            ],
            "sections": [
                {
                    "gid": hit.gid,
                    "distance_m": hit.distance_m,
                    "areas": list(hit.area_codes),
                    "taxa": hit.taxa,
                    "places": hit.places,
                }
                for hit in near.sections
            ],
            "in_permit_area": in_permit,
            "section_gid": matched_section,
            "permit_area": car.permit_area,
            "confirm_same_curb_m": settings.geo_confirm_same_curb_m,
            "conservative_radius_m": settings.geo_conservative_radius_m,
        }
    )


def _parse_bbox(bbox: str) -> tuple[float, float, float, float] | None:
    try:
        min_lon, min_lat, max_lon, max_lat = (float(part) for part in bbox.split(","))
    except ValueError:
        return None
    if not (-180 <= min_lon < max_lon <= 180 and -90 <= min_lat < max_lat <= 90):
        return None
    return min_lon, min_lat, max_lon, max_lat


def _miljo_collection(conn, box: tuple[float, float, float, float]) -> dict[str, Any]:
    min_lon, min_lat, max_lon, max_lat = box
    rows = geo.miljo_in_bbox(
        conn, min_lon=min_lon, min_lat=min_lat, max_lon=max_lon, max_lat=max_lat
    )
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "MultiLineString", "coordinates": json.loads(row["geom"])},
                "properties": {
                    "gid": row["gid"],
                    "day": row["day"],
                    "start": row["start_hour"],
                    "end": row["end_hour"],
                    "text": row["rule_text"],
                    "kind": row["kind"],
                    "colour": WINDOW_COLOURS.get((row["start_hour"], row["end_hour"]), "#62675c"),
                },
            }
            for row in rows
        ],
    }


def _permit_collection(
    conn, car: cars.Car, box: tuple[float, float, float, float]
) -> dict[str, Any]:
    if not car.permit_area:
        return {"type": "FeatureCollection", "features": []}
    min_lon, min_lat, max_lon, max_lat = box
    sections = geo.sections_in_bbox(
        conn,
        min_lon=min_lon,
        min_lat=min_lat,
        max_lon=max_lon,
        max_lat=max_lat,
        area_code=car.permit_area,
    )
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {
                    "type": "MultiLineString",
                    "coordinates": json.loads(row["geom"]),
                },
                "properties": {
                    "gid": row["gid"],
                    "taxa": row["taxa"],
                    "areas": json.loads(row["area_codes"]),
                    "colour": ZONE_COLOUR,
                },
            }
            for row in sections
        ],
    }


GEOJSON_HEADERS = {"Cache-Control": "private, max-age=60"}


@router.get("/api/cars/{car_id}/rules/geojson")
async def rules_geojson(request: Request, car_id: int, bbox: str, layer: str = "miljo") -> Any:
    """One vector layer inside a viewport, for the Leaflet map.

    ``layer=miljo`` (default) is the miljöparkering rules; ``layer=permit`` is the car's own
    boendeparkering area — the street sections where its permit code applies, so the map can
    show "you may stand here" instead of making the user guess.
    """
    if layer not in {"miljo", "permit"}:
        return api_error("invalid_layer", "layer ska vara miljo eller permit.", 422)
    box = _parse_bbox(bbox)
    if box is None:
        return api_error("invalid_bbox", "bbox ska vara minLon,minLat,maxLon,maxLat.", 422)
    user = current_user(request)
    settings = _settings(request)
    with closing(connect(settings)) as conn:
        car = car_for_member(conn, car_id, user)
        payload = (
            _permit_collection(conn, car, box)
            if layer == "permit"
            else _miljo_collection(conn, box)
        )
    return JSONResponse(payload, headers=GEOJSON_HEADERS)


@router.get("/api/share/{token}/rules/geojson")
async def share_rules_geojson(request: Request, token: str, bbox: str, layer: str = "miljo") -> Any:
    """The same two layers for a public share link: only the token's car and public data."""
    if layer not in {"miljo", "permit"}:
        return api_error("invalid_layer", "layer ska vara miljo eller permit.", 422)
    box = _parse_bbox(bbox)
    if box is None:
        return api_error("invalid_bbox", "bbox ska vara minLon,minLat,maxLon,maxLat.", 422)
    settings = _settings(request)
    now = _now()
    with closing(connect(settings)) as conn:
        share = shares.find(conn, token)
        car = cars.get(conn, share.car_id) if share else None
        if share is None or car is None or not shares.is_usable(share, car=car, now=now):
            return api_error("not_found", "Sidan finns inte.", 404)
        payload = (
            _permit_collection(conn, car, box)
            if layer == "permit"
            else _miljo_collection(conn, box)
        )
    return JSONResponse(payload, headers=GEOJSON_HEADERS)


@router.get("/share/{token}", response_class=HTMLResponse)
async def share_page(request: Request, token: str) -> Any:
    """The public map: no session, no car name — only where the car is right now."""
    settings = _settings(request)
    now = _now()
    with closing(connect(settings)) as conn:
        share = shares.find(conn, token)
        car = cars.get(conn, share.car_id) if share else None
        if share is None or car is None or not shares.is_usable(share, car=car, now=now):
            raise StarletteHTTPException(status_code=404, detail="Sidan finns inte.")
        parking = parkings.open_parking(conn, car.id)

    map_config = {
        "carId": None,
        "rulesBase": f"/api/share/{token}/rules/geojson",
        "lat": parking.lat if parking else None,
        "lon": parking.lon if parking else None,
        "permitArea": car.permit_area,
        "tileUrl": settings.map_tile_url,
        "attribution": settings.map_attribution,
    }
    return render(
        request,
        "share.html",
        parking=parking,
        car_permit_area=car.permit_area,
        map_config=map_config,
    )


# --- parkings over JSON (§10) --------------------------------------------------------


@router.post("/api/cars/{car_id}/parkings", status_code=201)
async def log_parking(request: Request, car_id: int) -> Any:
    user = current_user(request)
    settings = _settings(request)
    data = await json_body(request)
    now = datetime.now(UTC)

    try:
        lat = _as_float(data.get("lat"))
        lon = _as_float(data.get("lon"))
    except (TypeError, ValueError):
        return api_error("invalid_position", "Ange lat och lon.", 422)
    if lat is None or lon is None:
        return api_error("invalid_position", "Ange lat och lon.", 422)
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return api_error("invalid_position", "Positionen ligger utanför jorden.", 422)

    try:
        accuracy_m = _as_float(data.get("accuracy_m"))
    except (TypeError, ValueError):
        return api_error("invalid_position", "accuracy_m måste vara ett tal.", 422)
    if accuracy_m is not None and accuracy_m < 0:
        return api_error("invalid_position", "accuracy_m kan inte vara negativ.", 422)

    try:
        parked_at = _parse_parked_at(data.get("parked_at"), settings, now=now)
        chosen = [int(gid) for gid in (data.get("chosen_gids") or [])]
        section_raw = data.get("section_gid")
        section_gid = int(section_raw) if section_raw not in (None, "") else None
    except (TypeError, ValueError, parkings.ParkingError):
        return api_error("invalid_time", "Tiden eller regelvalet kunde inte läsas.", 422)

    with closing(connect(settings)) as conn:
        car = car_for_member(conn, car_id, user)
        try:
            parking = parkings.log_parking(
                conn,
                car=car,
                user_id=user.id,
                lat=lat,
                lon=lon,
                position_source=str(data.get("position_source") or "gps"),
                parked_at=parked_at,
                logged_at=now,
                settings=settings,
                accuracy_m=accuracy_m,
                note=data.get("note"),
                section_gid=section_gid,
                chosen_gids=chosen,
            )
        except parkings.InTheFuture as exc:
            return api_error("parked_in_the_future", str(exc), 422)
        except parkings.BeforeOpenParking as exc:
            return JSONResponse(
                {
                    "error": {"code": "before_open_parking", "message": str(exc)},
                    "parked_at": exc.parked_at.isoformat(timespec="seconds"),
                    "open_parked_at": exc.open_parked_at.isoformat(timespec="seconds"),
                },
                status_code=409,
            )
        except parkings.ParkingError as exc:
            return api_error("invalid_parking", str(exc), 400)
        rules = parkings.rules_of(conn, parking.id)
        card = parkings.describe(parking, car=car, rules=rules, now=now, settings=settings)
    return JSONResponse(
        {**parking.as_json(tz=settings.tz), "rules": _rules_json(rules), "card": _card_json(card)},
        status_code=201,
    )


@router.post("/api/parkings/{parking_id}/end")
async def end_parking(request: Request, parking_id: int) -> Any:
    user = current_user(request)
    settings = _settings(request)
    data = await json_body(request)
    reason = str(data.get("reason") or parkings.END_MOVED)
    now = datetime.now(UTC)

    with closing(connect(settings)) as conn:
        parking = parkings.get(conn, parking_id)
        if parking is None:
            return api_error("not_found", "Parkeringen finns inte.", 404)
        car = car_for_member(conn, parking.car_id, user)
        try:
            ended = parkings.end_parking(conn, parking.id, user_id=user.id, reason=reason, now=now)
        except parkings.ParkingError as exc:
            return api_error("invalid_end", str(exc), 409)
        card = parkings.describe(
            None, car=car, now=now, settings=settings, dataset_age_hours=_dataset_age_hours(conn)
        )
    return JSONResponse(
        {"parking": ended.as_json(tz=settings.tz), "card": _card_json(card)}, status_code=200
    )


@router.get("/api/cars/{car_id}/history")
async def history_api(
    request: Request, car_id: int, limit: int = 50, before: str | None = None
) -> Any:
    user = current_user(request)
    settings = _settings(request)
    limit = max(1, min(200, limit))
    with closing(connect(settings)) as conn:
        car_for_member(conn, car_id, user)
        rows = parkings.history(conn, car_id, limit=limit, before=before)
    items = []
    for row in rows:
        parking = parkings.Parking.from_row(row)
        items.append(
            {
                **parking.as_json(tz=settings.tz),
                "author": row["author_name"],
                "ended_by": row["ended_by_name"],
            }
        )
    return JSONResponse(
        {
            "items": items,
            "next_before": rows[-1]["parked_at"] if len(rows) == limit else None,
        }
    )


__all__ = ["CAR_COOKIE", "WINDOW_COLOURS", "car_json", "router"]
