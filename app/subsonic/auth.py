"""Subsonic authentication dependency.

Subsonic passes auth params in the query string for GET (and POST) requests.
Two methods are supported per spec:

* legacy: ``u`` + ``p`` where ``p`` is either the plaintext password or
  ``enc:<hex-encoded UTF-8 password>``
* token:   ``u`` + ``t`` + ``s`` where ``t = md5(password + salt)``

On failure we raise ``SubsonicError(40, ...)`` which the global handler turns
into a proper Subsonic error response (not an HTTP error).
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import sqlite3
from threading import Lock

from fastapi import Request
from .response import SubsonicError, ERR_WRONG_CREDENTIALS, ERR_CLIENT_TOO_OLD, ERR_SERVER_TOO_OLD

from ..config import settings

_version_lock = Lock()


def _hash_password(pw: str) -> str:
    return hashlib.md5(pw.encode("utf-8")).hexdigest()


def _validate_version(v: str | None):
    """Reject malformed/missing version param per Subsonic error codes."""
    if not v:
        # Missing version is tolerated by most clients; treat as missing param
        # only when we strictly need it. Most client libs always send it, so a
        # missing v is usually fine for /ping. We stay lenient.
        return
    if not (isinstance(v, str) and "." in v):
        raise SubsonicError(ERR_CLIENT_TOO_OLD, "Malformed version: " + str(v))
    try:
        major, minor = (int(p) for p in v.split(".")[:2])
    except ValueError:
        raise SubsonicError(ERR_CLIENT_TOO_OLD, "Malformed version: " + str(v))
    _version_lock.acquire()
    try:
        sv = settings.api_version
        smaj, smin = (int(p) for p in sv.split(".")[:2])
    finally:
        _version_lock.release()
    if major > smaj or (major == smaj and minor > smin):
        raise SubsonicError(ERR_SERVER_TOO_OLD, "Incompatible version: server " + sv)


def _create_user_table():
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(settings.db_path)
    conn.row_factory = sqlite3.Row
    # Single-user now, but schema supports many rows so multi-user can be added
    # later without altering the auth path.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS app_users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    existing = conn.execute("SELECT COUNT(*) FROM app_users").fetchone()[0]
    if existing == 0:
        conn.execute(
            "INSERT INTO app_users (username, password) VALUES (?, ?)",
            (settings.default_username, settings.default_password),
        )
    conn.commit()
    conn.close()


# Ensure the user table + default user exists at import time.
_create_user_table()


def local_client(request):
    try:
        return bool(request.client and ipaddress.ip_address(request.client.host).is_loopback)
    except ValueError:
        return False


def _authenticate(u: str | None, p: str | None, t: str | None, s: str | None, local=False, *, subsonic=True) -> bool:
    if not u:
        return False
    conn = sqlite3.connect(settings.db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM app_users WHERE username = ?", (u,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return False
    pw: str = row["password"]

    if not pw or (pw == "admin" and not local):
        return False
    if t is not None and s is not None:
        # token auth: t = md5(password + salt)
        return hmac_check(pw, s, t)
    if p is not None:
        if subsonic and p.startswith("enc:"):
            try:
                plain = bytes.fromhex(p[4:]).decode("utf-8")
            except Exception:
                return False
            return hmac.compare_digest(plain.encode(), pw.encode())
        return hmac.compare_digest(p.encode(), pw.encode())
    return False


def hmac_check(password: str, salt: str, token: str) -> bool:
    expected = hashlib.md5((password + salt).encode("utf-8")).hexdigest()
    return hmac_compare(expected, token)


def hmac_compare(a: str, b: str) -> bool:
    if len(a) != len(b):
        return False
    result = 0
    for x, y in zip(a, b):
        result |= ord(x) ^ ord(y)
    return result == 0


async def subsonic_auth(request: Request):
    """FastAPI dependency. Parses query params and validates credentials."""
    q = request.query_params
    u = q.get("u")
    p = q.get("p")
    t = q.get("t")
    s = q.get("s")
    v = q.get("v")
    c = q.get("c")
    _validate_version(v)
    if not _authenticate(u, p, t, s, local_client(request)):
        raise SubsonicError(ERR_WRONG_CREDENTIALS, "Wrong username or password")
    # return a small object the endpoints can use (username + client)
    return {"username": u, "client": c}
