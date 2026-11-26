"""Set non-secret dev keys in a .env file IN PLACE, keeping every other line byte for byte.

Usage: python -I scripts/env_upsert.py <path/.env> KEY=VALUE [KEY=VALUE ...]

The owner keeps real secrets in .env, so this never truncates or rewrites lines it does not own,
refuses to touch keys outside ALLOWED, never prints values, and replaces the file atomically
(write a sibling temp file with the same permissions, then rename).
"""

import os
import re
import sys
import tempfile
from pathlib import Path

ALLOWED = {"DATABASE_URL", "TEST_DATABASE_URL", "PG_PORT", "COMPOSE_PROJECT_NAME"}
_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


def upsert(path: Path, pairs: dict[str, str]) -> None:
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    out: list[str] = []
    done: set[str] = set()
    for line in lines:
        m = _LINE.match(line)
        key = m.group(1) if m else None
        if key in pairs:
            if key not in done:
                out.append(f"{key}={pairs[key]}")
                done.add(key)
            continue  # duplicate definitions of an owned key collapse into one
        out.append(line)
    out.extend(f"{k}={v}" for k, v in pairs.items() if k not in done)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".env.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join(out) + "\n")
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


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
        pairs[key] = value
    upsert(Path(argv[1]), pairs)
    print(f"env_upsert: set {', '.join(pairs)} in {argv[1]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
