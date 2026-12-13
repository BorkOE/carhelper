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

import logging
from contextlib import closing
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from . import cars, invites, members
from .config import Settings
from .db import connect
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


def _car_page(
    request: Request,
    car: cars.Car,
    user: User,
    *,
    status_code: int = 200,
    error: str | None = None,
    notice: str | None = None,
    invite_link: str | None = None,
) -> Any:
    with closing(connect(_settings(request))) as conn:
        everyone = cars.members(conn, car.id)
        role = cars.role_of(conn, car.id, user.id)
    can_manage = role == cars.ROLE_OWNER or user.is_admin
    response = render(
        request,
        "car.html",
        car=car,
        role=role or cars.ROLE_MEMBER,
        can_manage=can_manage,
        members=everyone,
        error=error,
        notice=notice,
        invite_link=invite_link,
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
    """Car + open parking for a member. Phase 5 adds the deadline and the rule set."""
    user = current_user(request)
    with closing(connect(_settings(request))) as conn:
        car = car_for_member(conn, car_id, user)
        role = cars.role_of(conn, car.id, user.id)
        row = conn.execute(
            "SELECT id, parked_at, lat, lon FROM parkings WHERE car_id = ? AND ended_at IS NULL",
            (car.id,),
        ).fetchone()
    open_parking = (
        None
        if row is None
        else {"id": row["id"], "parked_at": row["parked_at"], "lat": row["lat"], "lon": row["lon"]}
    )
    return JSONResponse(
        {
            "car": {
                "id": car.id,
                "name": car.name,
                "plate": car.plate,
                "permit_area": car.permit_area,
                "permit_max_days": car.permit_max_days,
                "archived": car.is_archived,
            },
            "role": role,
            "open_parking": open_parking,
            "deadline": None,  # phase 5
            "server_time": datetime.now(UTC).isoformat(timespec="seconds"),
        }
    )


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


__all__ = ["CAR_COOKIE", "car_json", "router"]
