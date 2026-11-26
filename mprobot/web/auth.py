"""One jury login: credentials from the environment, scrypt hash in `users`, HMAC-signed session cookie."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time

from fastapi import HTTPException, Request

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


def session_secret(settings) -> bytes:
    value = settings.web_session_secret.get_secret_value() or os.environ.get("WEB_SESSION_SECRET", "")
    # no configured secret: a per-process one (sessions end on restart)
    return value.encode() if value else _PROCESS_SECRET


_PROCESS_SECRET = secrets.token_bytes(32)


def _sign(secret: bytes, payload: str) -> str:
    return hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()


def make_token(secret: bytes, login: str, now: float | None = None) -> str:
    expires = int((now or time.time()) + SESSION_SECONDS)
    payload = f"{login}.{expires}"
    return f"{payload}.{_sign(secret, payload)}"


def read_token(secret: bytes, token: str | None) -> str | None:
    if not token:
        return None
    try:
        login, expires, sig = token.rsplit(".", 2)
        if int(expires) < time.time():
            return None
    except ValueError:
        return None
    return login if hmac.compare_digest(sig, _sign(secret, f"{login}.{expires}")) else None


def require_user(request: Request) -> str:
    login = read_token(session_secret(request.app.state.settings), request.cookies.get(COOKIE))
    if login is None:
        raise HTTPException(status_code=401, detail="нужен вход")
    return login
