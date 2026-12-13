"""User accounts: creation, resets, authentication and the login-attempt ledger.

The data layer for ``users`` and ``login_attempts`` (§8). No HTTP here: routes call these
functions, tests call them directly, and every one of them takes an explicit ``now``.

Rules that live in this module:

* accounts are created by an admin or the bootstrap CLI only (invariant 10 — there is no
  signup anywhere);
* a one-time password is shown **once**, stored only as a hash, and always arrives with
  ``must_change_password = 1`` so the first login is forced to set a real one;
* five failed logins per username *or* IP within the window lock further attempts (§10);
* the last admin cannot be demoted (the same footgun as "removing the only owner",
  invariant 21's cousin) — a broken install must always have someone who can fix it.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from .db import utc_iso
from .security import (
    MIN_PASSWORD_LENGTH,
    burn_password_check,
    generate_one_time_password,
    hash_password,
    password_problem,
    revoke_user_sessions,
    verify_password,
)

log = logging.getLogger("carhelper.users")

USERNAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{1,31}$")
MAX_DISPLAY_NAME_LENGTH = 60
# Attempt rows older than this are deleted whenever a login is recorded; the table is a
# lockout aid, not an audit log.
ATTEMPT_RETENTION = timedelta(days=30)


class UserError(ValueError):
    """Base for everything a caller may have to show the user in Swedish."""


class InvalidUsername(UserError):
    pass


class UsernameTaken(UserError):
    pass


class InvalidDisplayName(UserError):
    pass


class WeakPassword(UserError):
    pass


class LastAdmin(UserError):
    pass


class UnknownUser(UserError):
    pass


@dataclass(frozen=True)
class User:
    """The part of a user row the app actually renders. Never contains a password."""

    id: int
    username: str
    display_name: str
    is_admin: bool
    must_change_password: bool
    email: str | None = None
    notify_push: bool = True
    notify_email: bool = True
    disabled_at: str | None = None
    created_at: str | None = None

    @property
    def is_disabled(self) -> bool:
        return bool(self.disabled_at)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> User:
        return cls(
            id=row["id"],
            username=row["username"],
            display_name=row["display_name"],
            is_admin=bool(row["is_admin"]),
            must_change_password=bool(row["must_change_password"]),
            email=row["email"],
            notify_push=bool(row["notify_push"]),
            notify_email=bool(row["notify_email"]),
            disabled_at=row["disabled_at"],
            created_at=row["created_at"],
        )


class LoginStatus(StrEnum):
    OK = "ok"
    BAD_CREDENTIALS = "bad_credentials"
    LOCKED = "locked"


@dataclass(frozen=True)
class LoginResult:
    status: LoginStatus
    user_id: int | None = None


def normalize_username(raw: str) -> str:
    """Lower-case and trim; the users table is ``COLLATE NOCASE`` on top of this."""
    return (raw or "").strip().lower()


def check_username(raw: str) -> str:
    username = normalize_username(raw)
    if not USERNAME_PATTERN.match(username):
        raise InvalidUsername(
            "Användarnamnet ska vara 2–32 tecken: a–z, 0–9, punkt, bindestreck eller understreck."
        )
    return username


def check_display_name(raw: str) -> str:
    name = (raw or "").strip()
    if not name or len(name) > MAX_DISPLAY_NAME_LENGTH:
        raise InvalidDisplayName(f"Namnet ska vara 1–{MAX_DISPLAY_NAME_LENGTH} tecken.")
    return name


def check_password(password: str) -> None:
    problem = password_problem(password)
    if problem:
        raise WeakPassword(problem)


# --- reads -------------------------------------------------------------------------


def get(conn: sqlite3.Connection, user_id: int) -> User | None:
    row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return User.from_row(row) if row else None


def get_by_username(conn: sqlite3.Connection, username: str) -> User | None:
    row = conn.execute(
        "SELECT * FROM users WHERE username = ?", (normalize_username(username),)
    ).fetchone()
    return User.from_row(row) if row else None


def list_users(conn: sqlite3.Connection) -> list[User]:
    rows = conn.execute("SELECT * FROM users ORDER BY username").fetchall()
    return [User.from_row(row) for row in rows]


def count_admins(conn: sqlite3.Connection, *, exclude: int | None = None) -> int:
    """Active admins (disabled accounts cannot rescue an install)."""
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM users"
        " WHERE is_admin = 1 AND disabled_at IS NULL AND id IS NOT ?",
        (exclude,),
    ).fetchone()
    return int(row["n"])


# --- writes ------------------------------------------------------------------------


def create_user(
    conn: sqlite3.Connection,
    *,
    username: str,
    display_name: str,
    password: str,
    now: datetime,
    is_admin: bool = False,
    email: str | None = None,
    created_by: int | None = None,
    must_change_password: bool = False,
) -> User:
    """Create an account. Raises a :class:`UserError` with Swedish text on bad input."""
    username = check_username(username)
    display_name = check_display_name(display_name)
    check_password(password)
    if get_by_username(conn, username) is not None:
        raise UsernameTaken("Användarnamnet är upptaget.")

    cursor = conn.execute(
        "INSERT INTO users (username, display_name, password_hash, is_admin,"
        " must_change_password, email, created_at, created_by)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            username,
            display_name,
            hash_password(password),
            int(is_admin),
            int(must_change_password),
            (email or "").strip() or None,
            utc_iso(now),
            created_by,
        ),
    )
    created_id = cursor.lastrowid
    assert created_id is not None  # sqlite3 always reports one for an INSERT
    user = get(conn, int(created_id))
    assert user is not None  # just inserted
    log.info("user created: %s (admin=%s, by=%s)", user.username, is_admin, created_by)
    return user


def set_password(
    conn: sqlite3.Connection,
    user_id: int,
    password: str,
    *,
    now: datetime,
    must_change: bool = False,
) -> None:
    check_password(password)
    cursor = conn.execute(
        "UPDATE users SET password_hash = ?, must_change_password = ? WHERE id = ?",
        (hash_password(password), int(must_change), user_id),
    )
    if cursor.rowcount != 1:
        raise UnknownUser("Användaren finns inte.")
    log.info("password changed for user id=%s", user_id)


def reset_password(conn: sqlite3.Connection, user_id: int, *, now: datetime) -> str:
    """Hand the user a fresh one-time password and require a change at next login.

    Every existing session dies with it: a reset is what you do when an account may be
    compromised, so leaving the old cookies alive would defeat the point.
    """
    password = generate_one_time_password()
    set_password(conn, user_id, password, now=now, must_change=True)
    revoke_user_sessions(conn, user_id)
    log.info("password reset for user id=%s", user_id)
    return password


def set_disabled(conn: sqlite3.Connection, user_id: int, disabled: bool, *, now: datetime) -> User:
    user = get(conn, user_id)
    if user is None:
        raise UnknownUser("Användaren finns inte.")
    if disabled and user.is_admin and count_admins(conn, exclude=user_id) == 0:
        raise LastAdmin("Den sista adminstratören kan inte stängas av.")
    conn.execute(
        "UPDATE users SET disabled_at = ? WHERE id = ?",
        (utc_iso(now) if disabled else None, user_id),
    )
    if disabled:
        revoke_user_sessions(conn, user_id)  # disabling an account also logs it out
    updated = get(conn, user_id)
    assert updated is not None
    return updated


def set_admin(conn: sqlite3.Connection, user_id: int, is_admin: bool) -> User:
    user = get(conn, user_id)
    if user is None:
        raise UnknownUser("Användaren finns inte.")
    if not is_admin and user.is_admin and count_admins(conn, exclude=user_id) == 0:
        raise LastAdmin("Det måste finnas minst en adminstratör.")
    conn.execute("UPDATE users SET is_admin = ? WHERE id = ?", (int(is_admin), user_id))
    updated = get(conn, user_id)
    assert updated is not None
    return updated


def set_display_name(conn: sqlite3.Connection, user_id: int, display_name: str) -> User:
    name = check_display_name(display_name)
    cursor = conn.execute("UPDATE users SET display_name = ? WHERE id = ?", (name, user_id))
    if cursor.rowcount != 1:
        raise UnknownUser("Användaren finns inte.")
    updated = get(conn, user_id)
    assert updated is not None
    return updated


def set_contact(
    conn: sqlite3.Connection,
    user_id: int,
    *,
    email: str | None,
    notify_push: bool,
    notify_email: bool,
) -> User:
    """The settings page (§7.1): where we may reach this person, and on which channels."""
    address = (email or "").strip()
    if address and ("@" not in address or " " in address or len(address) > 254):
        raise UserError("E-postadressen ser inte ut som en adress.")
    cursor = conn.execute(
        "UPDATE users SET email = ?, notify_push = ?, notify_email = ? WHERE id = ?",
        (address or None, int(notify_push), int(notify_email), user_id),
    )
    if cursor.rowcount != 1:
        raise UnknownUser("Användaren finns inte.")
    updated = get(conn, user_id)
    assert updated is not None
    return updated


# --- login attempts and authentication ---------------------------------------------


def record_attempt(
    conn: sqlite3.Connection,
    *,
    username: str,
    ip: str | None,
    ok: bool,
    now: datetime,
) -> None:
    conn.execute(
        "INSERT INTO login_attempts (username, ip, at, ok) VALUES (?, ?, ?, ?)",
        (normalize_username(username)[:64], ip, utc_iso(now), int(ok)),
    )
    conn.execute("DELETE FROM login_attempts WHERE at < ?", (utc_iso(now - ATTEMPT_RETENTION),))


def recent_failures(
    conn: sqlite3.Connection,
    *,
    username: str,
    ip: str | None,
    now: datetime,
    window_minutes: int,
) -> int:
    """Failures for this username **or** this address inside the window.

    Counting either key (not just the pair) means rotating the username does not reset the
    counter, and hammering one name from many addresses does not either. For a two-person
    app the extra strictness costs nothing.
    """
    cutoff = utc_iso(now - timedelta(minutes=window_minutes))
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM login_attempts"
        " WHERE ok = 0 AND at > ? AND (username = ? OR (? IS NOT NULL AND ip = ?))",
        (cutoff, normalize_username(username), ip, ip),
    ).fetchone()
    return int(row["n"])


def authenticate(
    conn: sqlite3.Connection,
    *,
    username: str,
    password: str,
    now: datetime,
    ip: str | None = None,
    max_attempts: int = 5,
    window_minutes: int = 15,
) -> LoginResult:
    """Check a username/password pair, recording the attempt either way.

    A disabled account and an unknown one answer the same way (``BAD_CREDENTIALS``): the
    login form must not say which half was wrong (§7.2).
    """
    if recent_failures(conn, username=username, ip=ip, now=now, window_minutes=window_minutes) >= (
        max_attempts
    ):
        log.warning("login locked out for %r from %s", username, ip)
        return LoginResult(LoginStatus.LOCKED)

    user = get_by_username(conn, username)
    if user is None or user.is_disabled:
        burn_password_check(password)
        record_attempt(conn, username=username, ip=ip, ok=False, now=now)
        return LoginResult(LoginStatus.BAD_CREDENTIALS)

    if not verify_password(password, _password_hash(conn, user.id)):
        record_attempt(conn, username=username, ip=ip, ok=False, now=now)
        return LoginResult(LoginStatus.BAD_CREDENTIALS)

    record_attempt(conn, username=username, ip=ip, ok=True, now=now)
    return LoginResult(LoginStatus.OK, user.id)


def _password_hash(conn: sqlite3.Connection, user_id: int) -> str | None:
    row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
    return None if row is None else row["password_hash"]


def change_own_password(
    conn: sqlite3.Connection,
    *,
    user: User,
    current: str,
    new: str,
    now: datetime,
) -> None:
    """Verify the current password and replace it. Raises on a wrong current password."""
    if not verify_password(current, _password_hash(conn, user.id)):
        raise WeakPassword("Nuvarande lösenord stämmer inte.")
    if current == new:
        raise WeakPassword("Välj ett annat lösenord än det du har.")
    set_password(conn, user.id, new, now=now, must_change=False)


__all__ = [
    "MIN_PASSWORD_LENGTH",
    "InvalidDisplayName",
    "InvalidUsername",
    "LastAdmin",
    "LoginResult",
    "LoginStatus",
    "UnknownUser",
    "User",
    "UserError",
    "UsernameTaken",
    "WeakPassword",
    "authenticate",
    "change_own_password",
    "check_display_name",
    "check_password",
    "check_username",
    "count_admins",
    "create_user",
    "get",
    "get_by_username",
    "list_users",
    "normalize_username",
    "recent_failures",
    "record_attempt",
    "reset_password",
    "set_admin",
    "set_disabled",
    "set_display_name",
    "set_password",
]
