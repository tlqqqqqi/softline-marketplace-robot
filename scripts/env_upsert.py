"""Add missing non-secret dev keys to a .env file. ADD-ONLY: existing lines are never changed.

Usage: python -I scripts/env_upsert.py <path/.env> KEY=VALUE [KEY=VALUE ...]

The owner keeps real secrets in .env, so this script:
- only appends keys that are not defined yet (an existing value always wins, with a warning
  naming the key, never the value);
- refuses keys outside ALLOWED and values containing newlines or quotes;
- understands quoted multi-line values, so a `KEY=` line inside one is not taken as a definition;
- never prints values, never rewrites or truncates the file (append only; a new file is 0600).
"""

import os
import re
import sys
from pathlib import Path

ALLOWED = {"DATABASE_URL", "TEST_DATABASE_URL", "PG_PORT", "COMPOSE_PROJECT_NAME"}
_DEF = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
_UNSAFE = re.compile(r"[\r\n\"'`\\]")


def _closes(text: str, quote: str) -> bool:
    """True when `text` contains an unescaped closing `quote`."""
    escaped = False
    for ch in text:
        if escaped:
            escaped = False
        elif ch == "\\" and quote == '"':
            escaped = True
        elif ch == quote:
            return True
    return False


def defined_keys(text: str) -> set[str]:
    keys: set[str] = set()
    open_quote: str | None = None
    for line in text.splitlines():
        if open_quote is not None:
            if _closes(line, open_quote):
                open_quote = None
            continue
        m = _DEF.match(line)
        if not m:
            continue
        keys.add(m.group(1))
        value = m.group(2)
        if value[:1] in ("'", '"') and not _closes(value[1:], value[0]):
            open_quote = value[0]
    return keys


def add_missing(path: Path, pairs: dict[str, str]) -> list[str]:
    """Append keys missing from `path`. Returns the keys that were already defined (kept)."""
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    existing = defined_keys(text)
    kept = [k for k in pairs if k in existing]
    new = [f"{k}={v}" for k, v in pairs.items() if k not in existing]
    if not new:
        return kept
    prefix = "\n" if text and not text.endswith("\n") else ""
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(prefix + "\n".join(new) + "\n")
    return kept


def main(argv: list[str]) -> int:
    if len(argv) < 3:
        print(__doc__, file=sys.stderr)
        return 2
    pairs: dict[str, str] = {}
    for arg in argv[2:]:
        key, sep, value = arg.partition("=")
        if not sep or key not in ALLOWED:
            print(f"env_upsert: refusing key {key!r} (allowed: {sorted(ALLOWED)})", file=sys.stderr)
            return 2
        if _UNSAFE.search(value):
            print(f"env_upsert: refusing {key}: value contains a newline, quote or backslash", file=sys.stderr)
            return 2
        pairs[key] = value
    kept = add_missing(Path(argv[1]), pairs)
    for key in kept:
        print(f"env_upsert: {key} already set in {argv[1]}, kept as is", file=sys.stderr)
    added = [k for k in pairs if k not in kept]
    print(f"env_upsert: added {', '.join(added) or 'nothing'} to {argv[1]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
