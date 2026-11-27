"""ЕАТ «Берёзка» anti-DDoS shield: `__js_p_` -> `__jhash_`, solved in pure Python.

The shield answers HTTP 200 with a ~13 KB HTML page (detect by body, never by status), sets the
cookie `__js_p_=<code>,<max-age>,...` and asks the browser to compute `get_jhash(code)` - a fixed
loop of 1 677 696 XOR steps (~0.3 s in Python) - and send it back as `__jhash_` together with
`__jua_` (the URL-encoded User-Agent).

Three facts observed live, without which it does not pass:
1. solve on the API host itself: `__js_p_` is host-only and its code differs per host;
2. `__js_p_` must be echoed back with `__jhash_` (keep it in the client's cookie jar);
3. the User-Agent must look like a browser (the shield rejects `bot|curl|python|...`), and the
   header and the `__jua_` cookie must carry the same string.
"""

from __future__ import annotations

import urllib.parse

from mprobot.sources.base import TransportError

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)
JS_P_COOKIE = "__js_p_"
JHASH_COOKIE = "__jhash_"
JUA_COOKIE = "__jua_"
_MARKER = b"get_jhash"


class EatShieldError(TransportError):
    """The shield was not passed: the platform's run fails as unreachable, not as parse drift."""


def is_challenge(body: bytes) -> bool:
    """The body is the shield page, not an API answer (both come with HTTP 200)."""
    return _MARKER in body


def parse_js_p_code(raw: str | None) -> int:
    """`"332,21600,1,0,0"` -> 332; empty or not a number -> EatShieldError (never a guess)."""
    if not raw:
        raise EatShieldError(f"agregatoreat shield: challenge served without a {JS_P_COOKIE} cookie")
    head = raw.split(",", 1)[0].strip()
    try:
        return int(head)
    except ValueError as exc:
        raise EatShieldError(f"agregatoreat shield: unparseable {JS_P_COOKIE} cookie {raw!r}") from exc


def get_jhash(code: int) -> int:
    """Exact port of the page's `get_jhash(b)`.

    JS and Python `%` differ only on negative operands; x stays in [0, 16776960) for code >= 0,
    so a negative code is rejected instead of hashed differently.
    """
    if code < 0:
        raise EatShieldError(f"agregatoreat shield: negative {JS_P_COOKIE} code {code}")
    x = 123456789
    k = 0
    for i in range(1677696):
        x = ((x + code) ^ (x + (x % 3) + (x % 17) + code) ^ i) % 16776960
        if x % 117 == 0:
            k = (k + 1) % 1111
    return k


def encode_user_agent(user_agent: str) -> str:
    """The page's `fixedEncodeURIComponent`: only `A-Za-z0-9-_.~` stay unescaped."""
    return urllib.parse.quote(user_agent, safe="")


def shield_cookies(jhash: int, user_agent: str) -> dict[str, str]:
    """The two cookies the page sets from JS (names -> values; the jar keeps `__js_p_`)."""
    return {JHASH_COOKIE: str(jhash), JUA_COOKIE: encode_user_agent(user_agent)}
