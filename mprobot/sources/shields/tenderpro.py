"""Tender.Pro anti-DDoS shield ("Testing..." page, HTTP 503), solved in pure Python.

The page's script tries i = 0, 1, 2, ... until bytes [n] and [n+1] of SHA-1(`<challenge><i>`) equal
two constants (0xb0, 0x0b when captured), n = int(challenge[0], 16); then it sets the cookie
`res=<challenge><i>` and reloads. Deterministic, a fraction of a second.

The script is obfuscated: literals sit in a rotated string array. Their roles are told apart by
shape (challenge = 40 hex chars, cookie name = identifier ending in `=`); the byte constants and
the challenge index come from regexes over the expression structure, not variable names. Any
shape we do not recognise is a TenderproShieldError, never a guess.
"""

from __future__ import annotations

import hashlib
import re

from mprobot.sources.base import TransportError

_TITLE_MARKER = b"<title>Testing...</title>"
_STRING_ARRAY_RE = re.compile(r"=\[((?:'[^']*',?)+)\];")
_LITERAL_RE = re.compile(r"'([^']*)'")
_CHALLENGE_RE = re.compile(r"^[0-9A-Fa-f]{40}$")
_COOKIE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=$")
# `let n1=parseInt('0x'+c[0x0]);` - which challenge char gives the byte index
_INDEX_RE = re.compile(r"parseInt\('0x'\+\w+\[(0x[0-9a-fA-F]+)\]\)")
# `if(s[n1]===0xb0&&s[n1+0x1]===0xb)` - the two target bytes
_TARGET_RE = re.compile(r"(\w+)\[(\w+)\]===(0x[0-9a-fA-F]+)&&\1\[\2\+0x1\]===(0x[0-9a-fA-F]+)")

# expected ~65 536 tries (16 bits); the cap bounds CPU if the platform raises the difficulty
MAX_ITERATIONS = 20_000_000


class TenderproShieldError(TransportError):
    """The shield was not recognised or not solved: the run fails as unreachable."""


def is_challenge(body: bytes) -> bool:
    return _TITLE_MARKER in body and b"document['cookie']" in body


def solve(body: bytes, *, max_iterations: int = MAX_ITERATIONS) -> tuple[str, str]:
    """Challenge page -> (cookie name, value)."""
    text = body.decode("utf-8", errors="replace")
    array = _STRING_ARRAY_RE.search(text)
    if array is None:
        raise TenderproShieldError("tenderpro shield: string array not found")
    literals = _LITERAL_RE.findall(array.group(1))
    challenges = [s for s in literals if _CHALLENGE_RE.match(s)]
    names = [s for s in literals if _COOKIE_NAME_RE.match(s)]
    if len(challenges) != 1 or len(names) != 1:
        raise TenderproShieldError(
            f"tenderpro shield: expected one challenge and one cookie name, got {len(challenges)}/{len(names)}"
        )
    index = _INDEX_RE.search(text)
    target = _TARGET_RE.search(text)
    if index is None or target is None:
        raise TenderproShieldError("tenderpro shield: proof-of-work condition not found")
    challenge = challenges[0]
    n = int(challenge[int(index.group(1), 16)], 16)
    first, second = int(target.group(3), 16), int(target.group(4), 16)
    prefix = challenge.encode("ascii")
    for i in range(max_iterations):
        digest = hashlib.sha1(prefix + str(i).encode("ascii")).digest()
        if digest[n] == first and digest[n + 1] == second:
            return names[0][:-1], f"{challenge}{i}"
    raise TenderproShieldError(f"tenderpro shield: no solution within {max_iterations} iterations")
