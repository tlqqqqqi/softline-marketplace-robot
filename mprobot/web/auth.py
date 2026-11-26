"""One jury login: credentials from the environment, scrypt hash in `users`, HMAC-signed session cookie."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import secrets
import time

from fastapi import HTTPException, Request

log = logging.getLogger(__name__)

COOKIE = "mprobot_session"
SESSION_SECONDS = 7 * 24 * 3600
_N, _R, _P = 2**14, 8, 1


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return f"scrypt${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_b64, digest_b64 = stored.split("$")
    except ValueError:
        return False
    if scheme != "scrypt":
        return False
    expected = hash_password(password, base64.b64decode(salt_b64)).split("$")[2]
    return hmac.compare_digest(expected, digest_b64)


def env_credentials(settings) -> tuple[str, str]:
    """WEB_LOGIN/WEB_PASSWORD from Settings; JURY_LOGIN/JURY_PASSWORD env as a fallback."""
    login = settings.web_login or os.environ.get("JURY_LOGIN", "")
    password = settings.web_password.get_secret_value() or os.environ.get("JURY_PASSWORD", "")
    return login, password


def credential_version(secret: bytes, login: str, password: str) -> str:
    """Binds a session to the configured credentials: a new WEB_LOGIN/WEB_PASSWORD ends old sessions."""
    return hmac.new(secret, f"{login}\0{password}".encode(), hashlib.sha256).hexdigest()[:16]


def session_secret(settings) -> bytes:
    global _warned_no_secret
    value = settings.web_session_secret.get_secret_value() or os.environ.get("WEB_SESSION_SECRET", "")
    if value:
        return value.encode()
    if not _warned_no_secret:
        _warned_no_secret = True
        log.warning("WEB_SESSION_SECRET is empty: using a per-process secret, sessions end on restart")
    return _PROCESS_SECRET


_PROCESS_SECRET = secrets.token_bytes(32)
_warned_no_secret = False


def _sign(secret: bytes, payload: str) -> str:
    return hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()


def make_token(secret: bytes, login: str, version: str = "", now: float | None = None) -> str:
    expires = int((now or time.time()) + SESSION_SECONDS)
    payload = f"{login}.{version}.{expires}"
    return f"{payload}.{_sign(secret, payload)}"


def read_session(secret: bytes, token: str | None) -> tuple[str, str] | None:
    """(login, credential version) of a valid, unexpired token; None for anything else, never an error."""
    if not token:
        return None
    try:
        login, version, expires, sig = token.rsplit(".", 3)
        if not expires.isascii() or int(expires) < time.time():
            return None
        expected = _sign(secret, f"{login}.{version}.{expires}")
        if not hmac.compare_digest(sig.encode("utf-8", "replace"), expected.encode()):
            return None
    except (ValueError, TypeError, UnicodeError):
        return None
    return login, version


def read_token(secret: bytes, token: str | None) -> str | None:
    session = read_session(secret, token)
    return session[0] if session else None


def require_user(request: Request) -> str:
    settings = request.app.state.settings
    secret = session_secret(settings)
    session = read_session(secret, request.cookies.get(COOKIE))
    env_login, env_password = env_credentials(settings)
    if (session is None or not env_login or session[0] != env_login
            or not hmac.compare_digest(session[1].encode("utf-8", "replace"),
                                    credential_version(secret, env_login, env_password).encode())):
        raise HTTPException(status_code=401, detail="нужен вход")
    return session[0]
