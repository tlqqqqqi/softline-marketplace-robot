"""Tender.Pro shield ("Testing..." SHA-1 proof-of-work): pure logic on the captured 503 page."""

import hashlib
from pathlib import Path

import pytest

from mprobot.sources.base import TransportError
from mprobot.sources.shields.tenderpro import TenderproShieldError, is_challenge, solve

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "tenderpro"
CHALLENGE = (FIX / "shield_challenge.html").read_bytes()
LISTING = (FIX / "listing_open_purchases_p0.html").read_bytes()
LIVE_CHALLENGE = "DDCFA5174E253C34CBC49FC4F38BE2597523755B"


def test_recognises_the_challenge_page_and_not_a_listing():
    assert is_challenge(CHALLENGE)
    assert not is_challenge(LISTING)


def test_solves_to_the_answer_the_platform_accepted():
    assert solve(CHALLENGE) == ("res", f"{LIVE_CHALLENGE}127301")


def test_solves_todays_page_to_the_cookie_the_platform_accepted():
    page = (FIX / "shield_challenge_2026-11-27.html").read_bytes()
    assert is_challenge(page)
    assert solve(page) == ("res", "B159D0C4433CC7BFC4978B4F598AFC20752E1C7C381042")  # 200 with it, live


def test_the_answer_satisfies_the_proof_of_work_condition():
    _, value = solve(CHALLENGE)
    digest = hashlib.sha1(value.encode()).digest()
    n = int(LIVE_CHALLENGE[0], 16)
    assert (digest[n], digest[n + 1]) == (0xB0, 0x0B)


def test_unrecognised_page_is_a_shield_error_not_a_guess():
    with pytest.raises(TenderproShieldError):
        solve(b"<title>Testing...</title><script>document['cookie']='x'</script>")


def test_iteration_cap_is_a_shield_error():
    with pytest.raises(TenderproShieldError, match="iterations"):
        solve(CHALLENGE, max_iterations=10)


def test_shield_error_is_a_transport_error():
    assert issubclass(TenderproShieldError, TransportError)
