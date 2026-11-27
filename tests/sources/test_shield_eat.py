"""ЕАТ «Берёзка» shield (`__js_p_` -> `__jhash_`): pure logic on the captured challenge page, no HTTP."""

import re
import urllib.parse
from pathlib import Path

import pytest

from mprobot.sources.base import TransportError
from mprobot.sources.shields.eat import (
    JHASH_COOKIE,
    JUA_COOKIE,
    USER_AGENT,
    EatShieldError,
    encode_user_agent,
    get_jhash,
    is_challenge,
    parse_js_p_code,
    shield_cookies,
)

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "agregatoreat"
CHALLENGE = (FIX / "shield_challenge.html").read_bytes()


def test_captured_challenge_page_is_recognised_and_api_json_is_not():
    assert is_challenge(CHALLENGE)
    assert not is_challenge((FIX / "search_empty.json").read_bytes())
    assert not is_challenge((FIX / "search_licenziya.json").read_bytes())


def test_loop_constants_match_the_captured_page():
    js = CHALLENGE.decode()
    body = re.search(r"function get_jhash\(b\) \{(.+?)return k;\}", js, re.S).group(1)
    for fragment in ("var x = 123456789", "i < 1677696", "% 16776960", "x % 117 == 0", "k = (k + 1) % 1111"):
        assert fragment in body


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (367, 1091),  # accepted by the server live: __js_p_=367,... -> __jhash_=1091 -> JSON
        (150, 250),  # accepted live again 2026-11-27 (challenge -> 307 -> 200 JSON)
        (332, 182),
        (145, 777),
        (0, 489),
    ],
)
def test_python_port_reproduces_the_javascript_hash(code, expected):
    assert get_jhash(code) == expected


def test_negative_code_is_rejected():
    with pytest.raises(EatShieldError):
        get_jhash(-1)


def test_js_p_cookie_yields_its_first_field():
    assert parse_js_p_code("332,21600,1,0,0") == 332


@pytest.mark.parametrize("raw", [None, "", "nope,21600,0,0,0"])
def test_missing_or_bad_js_p_cookie_is_a_shield_error(raw):
    with pytest.raises(EatShieldError):
        parse_js_p_code(raw)


def test_shield_error_is_a_transport_error():
    assert issubclass(EatShieldError, TransportError)


def test_user_agent_encoding_matches_the_browser_cookie():
    ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36")
    assert encode_user_agent(ua) == (
        "Mozilla%2F5.0%20%28Windows%20NT%2010.0%3B%20Win64%3B%20x64%29%20"
        "AppleWebKit%2F537.36%20%28KHTML%2C%20like%20Gecko%29%20"
        "Chrome%2F128.0.0.0%20Safari%2F537.36"
    )


@pytest.mark.parametrize(
    ("raw", "encoded"),
    [("!", "%21"), ("'", "%27"), ("(", "%28"), (")", "%29"), ("*", "%2A"),
     ("-", "-"), ("_", "_"), (".", "."), ("~", "~")],
)
def test_fixed_encode_uri_component_characters(raw, encoded):
    assert encode_user_agent(raw) == encoded


def test_shield_cookies_and_browser_user_agent():
    cookies = shield_cookies(182, USER_AGENT)
    assert cookies == {JHASH_COOKIE: "182", JUA_COOKIE: encode_user_agent(USER_AGENT)}
    assert urllib.parse.unquote(cookies[JUA_COOKIE]) == USER_AGENT
    assert USER_AGENT.startswith("Mozilla/5.0")
    assert not any(t in USER_AGENT.lower() for t in ("bot", "curl", "python", "httpx"))
