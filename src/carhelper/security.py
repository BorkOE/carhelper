"""Passwords, sessions and CSRF tokens.

Everything that touches a secret lives here (§3 D9, invariants 11 and 22's spirit):

* passwords are ``scrypt$n$r$p$salt$hash`` (memory-hard, stdlib — no argon2 dependency);
* a session is a random token in an HttpOnly cookie and **only its SHA-256** in the database;
* CSRF is a double-submit token: an HttpOnly cookie plus the value echoed in the form or in
  the ``X-CSRF-Token`` header. It exists before a session does, which is what lets the login
  form itself be CSRF-checked (§15);
* nothing here logs, returns or prints a password or a token.

Pure functions take an explicit ``now`` (§13 clock discipline); the routes pass
``datetime.now(UTC)``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from .db import utc_iso

log = logging.getLogger("carhelper.security")

# §3 D9 / §12 phase 3: scrypt n=2^15, r=8, p=1, 16-byte salt. The hash string carries the
# parameters, so raising them later keeps old hashes verifiable.
SCRYPT_N = 2**15
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_SALT_BYTES = 16
SCRYPT_KEY_BYTES = 32
# OpenSSL's default ceiling is 32 MiB and n=2^15,r=8 needs ~33.5 MiB; without this the hash
# raises "memory limit exceeded" on the first call.
SCRYPT_MAXMEM = 2 * SCRYPT_N * SCRYPT_R * 128

SCRYPT_SCHEME = "scrypt"
HASH_SEPARATOR = "$"
MIN_PASSWORD_LENGTH = 10

SESSION_COOKIE = "ch_session"
CSRF_COOKIE = "ch_csrf"
CSRF_HEADER = "X-CSRF-Token"
SESSION_TOKEN_BYTES = 32
# Rewriting ``last_seen_at`` on every request would be a write per static file; once an hour
# is plenty to answer "is this session still in use".
LAST_SEEN_RESOLUTION = timedelta(hours=1)

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# Password alphabet without look-alikes (no i, l, o, 0, 1) — the admin reads these aloud
# over the phone to the other member.
_PASSWORD_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
_ONE_TIME_PASSWORD_GROUPS = 4
_ONE_TIME_PASSWORD_GROUP_LEN = 4


class PasswordError(ValueError):
    """The password cannot be hashed (empty, too short)."""


# --- passwords ----------------------------------------------------------------------


def password_problem(password: str) -> str | None:
    """Why this password is unacceptable, or ``None`` when it is fine.

    Returns Swedish text because the caller shows it to the user.
    """
    if not password:
        return "Lösenordet får inte vara tomt."
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Lösenordet måste vara minst {MIN_PASSWORD_LENGTH} tecken."
    if password.strip() != password:
        return "Lösenordet får inte börja eller sluta med blanksteg."
    return None


def hash_password(password: str, *, salt: bytes | None = None) -> str:
    """Hash a password into ``scrypt$n$r$p$<salt_b64>$<hash_b64>`` (§8's documented format)."""
    if not password:
        raise PasswordError("password must not be empty")
    salt = salt or secrets.token_bytes(SCRYPT_SALT_BYTES)
    derived = _scrypt(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
    return HASH_SEPARATOR.join(
        (
            SCRYPT_SCHEME,
            str(SCRYPT_N),
            str(SCRYPT_R),
            str(SCRYPT_P),
            _b64(salt),
            _b64(derived),
        )
    )


def verify_password(password: str, stored: str | None) -> bool:
    """Constant-time check. ``False`` for a malformed or foreign hash, never an exception."""
    if not password or not stored:
        return False
    try:
        scheme, n_text, r_text, p_text, salt_b64, hash_b64 = stored.split(HASH_SEPARATOR)
        if scheme != SCRYPT_SCHEME:
            return False
        n, r, p = int(n_text), int(r_text), int(p_text)
        # Bounds only guard against a hash planted in the database turning into a DoS.
        if not (2**12 <= n <= 2**20 and 1 <= r <= 32 and 1 <= p <= 16):
            return False
        salt = _unb64(salt_b64)
        expected = _unb64(hash_b64)
    except (ValueError, TypeError):
        return False
    derived = _scrypt(password, salt, n, r, p)
    return hmac.compare_digest(derived, expected)


_dummy_hash: str | None = None


def burn_password_check(password: str) -> None:
    """Spend the same time as a real check, so a missing user is not faster than a wrong one.

    Without this, "Fel användarnamn eller lösenord" leaks *which* half was wrong through
    response time, which is exactly what the vague message exists to prevent.
    """
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = hash_password("timing-equaliser-not-a-real-password")
    verify_password(password, _dummy_hash)


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=SCRYPT_KEY_BYTES,
        maxmem=max(SCRYPT_MAXMEM, 2 * n * r * 128),
    )


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"), validate=True)


# --- one-time passwords -------------------------------------------------------------


def generate_one_time_password() -> str:
    """``k7m2-p9xq-3rvt-h5wn`` — readable over the phone, ~76 bits of entropy."""
    groups = [
        "".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(_ONE_TIME_PASSWORD_GROUP_LEN))
        for _ in range(_ONE_TIME_PASSWORD_GROUPS)
    ]
    return "-".join(groups)


# --- sessions -----------------------------------------------------------------------


def new_session_token() -> str:
    return secrets.token_urlsafe(SESSION_TOKEN_BYTES)


def hash_token(token: str) -> str:
    """The only form of a session token that may reach the database."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Session:
    token: str  # plaintext: goes into the cookie and nowhere else
    expires_at: datetime


def create_session(
    conn: sqlite3.Connection,
    user_id: int,
    *,
    now: datetime,
    ttl_days: int,
    user_agent: str | None = None,
    ip: str | None = None,
) -> Session:
    """Insert a session row and return the token the browser will carry."""
    token = new_session_token()
    expires_at = now + timedelta(days=ttl_days)
    conn.execute(
        "INSERT INTO sessions (token_hash, user_id, created_at, expires_at, last_seen_at,"
        " user_agent, ip) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            hash_token(token),
            user_id,
            utc_iso(now),
            utc_iso(expires_at),
            utc_iso(now),
            (user_agent or "")[:200] or None,
            ip,
        ),
    )
    return Session(token=token, expires_at=expires_at)


def load_session(conn: sqlite3.Connection, token: str, *, now: datetime) -> sqlite3.Row | None:
    """The user row behind a session token, or ``None`` when the session is dead.

    Dead means: unknown hash, expired (the row is deleted), or the account was disabled
    (that session is revoked, so disabling a user also logs them out).
    """
    row = conn.execute(
        "SELECT s.id AS session_id, s.expires_at AS session_expires_at,"
        " s.last_seen_at AS session_last_seen_at, u.*"
        " FROM sessions s JOIN users u ON u.id = s.user_id"
        " WHERE s.token_hash = ?",
        (hash_token(token),),
    ).fetchone()
    if row is None:
        return None

    expires_at = datetime.fromisoformat(row["session_expires_at"])
    if expires_at <= now:
        conn.execute("DELETE FROM sessions WHERE id = ?", (row["session_id"],))
        return None
    if row["disabled_at"]:
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (row["id"],))
        return None

    last_seen = datetime.fromisoformat(row["session_last_seen_at"])
    if now - last_seen >= LAST_SEEN_RESOLUTION:
        conn.execute(
            "UPDATE sessions SET last_seen_at = ? WHERE id = ?",
            (utc_iso(now), row["session_id"]),
        )
    return row


def revoke_session(conn: sqlite3.Connection, token: str | None) -> None:
    if not token:
        return
    conn.execute("DELETE FROM sessions WHERE token_hash = ?", (hash_token(token),))


def revoke_user_sessions(
    conn: sqlite3.Connection, user_id: int, *, keep_token: str | None = None
) -> int:
    """Log a user out everywhere (password change, reset, disable). Returns rows deleted."""
    if keep_token is None:
        cursor = conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    else:
        cursor = conn.execute(
            "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
            (user_id, hash_token(keep_token)),
        )
    return cursor.rowcount or 0


def purge_expired_sessions(conn: sqlite3.Connection, *, now: datetime) -> int:
    """Housekeeping, called from the boot path: expired rows are worthless."""
    cursor = conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (utc_iso(now),))
    return cursor.rowcount or 0


# --- CSRF ---------------------------------------------------------------------------


def new_csrf_token() -> str:
    return secrets.token_urlsafe(SESSION_TOKEN_BYTES)


def csrf_matches(submitted: str | None, expected: str | None) -> bool:
    if not submitted or not expected:
        return False
    return hmac.compare_digest(submitted, expected)


__all__ = [
    "CSRF_COOKIE",
    "CSRF_HEADER",
    "MIN_PASSWORD_LENGTH",
    "SAFE_METHODS",
    "SESSION_COOKIE",
    "PasswordError",
    "Session",
    "burn_password_check",
    "create_session",
    "csrf_matches",
    "generate_one_time_password",
    "hash_password",
    "hash_token",
    "load_session",
    "new_csrf_token",
    "new_session_token",
    "password_problem",
    "purge_expired_sessions",
    "revoke_session",
    "revoke_user_sessions",
    "verify_password",
]
