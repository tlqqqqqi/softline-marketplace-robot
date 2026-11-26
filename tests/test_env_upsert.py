"""scripts/env_upsert.py: bootstrap's only way to touch .env. Add-only: it never changes an existing line."""

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "env_upsert.py"

OWNER_ENV = (
    "# owner secrets\n"
    "OPENROUTER_API_KEY=sk-secret\n"
    'PEM="-----BEGIN-----\n'
    "DATABASE_URL=inside-a-quoted-value\n"
    '-----END-----"\n'
    "RECIPIENT='a@b.c'\n"
)


def _run(env: Path, *pairs: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-I", str(SCRIPT), str(env), *pairs], capture_output=True, text=True)


def test_adds_missing_keys_and_keeps_every_existing_byte(tmp_path):
    env = tmp_path / ".env"
    env.write_text(OWNER_ENV)
    result = _run(env, "DATABASE_URL=postgresql+asyncpg://x/dev", "TEST_DATABASE_URL=postgresql+asyncpg://x/t_test")
    assert result.returncode == 0, result.stderr
    # the DATABASE_URL= line inside the quoted PEM value is not a definition: the key is still added
    assert env.read_text() == OWNER_ENV + (
        "DATABASE_URL=postgresql+asyncpg://x/dev\nTEST_DATABASE_URL=postgresql+asyncpg://x/t_test\n")
    assert "sk-secret" not in result.stdout + result.stderr


def test_never_replaces_an_existing_value(tmp_path):
    env = tmp_path / ".env"
    env.write_text("export DATABASE_URL = mine\nKEEP=1")  # no trailing newline
    result = _run(env, "DATABASE_URL=other", "TEST_DATABASE_URL=t")
    assert result.returncode == 0
    assert env.read_text() == "export DATABASE_URL = mine\nKEEP=1\nTEST_DATABASE_URL=t\n"
    assert "DATABASE_URL" in result.stderr and "mine" not in result.stderr  # warns, never shows values


def test_creates_missing_file_private(tmp_path):
    env = tmp_path / ".env"
    assert _run(env, "DATABASE_URL=u").returncode == 0
    assert env.read_text() == "DATABASE_URL=u\n"
    assert env.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "pair", ["OPENROUTER_API_KEY=x", "DATABASE_URL=a\nB=c", 'DATABASE_URL="q"', "DATABASE_URL=it's"]
)
def test_rejects_foreign_keys_and_unsafe_values(tmp_path, pair):
    env = tmp_path / ".env"
    env.write_text("OPENROUTER_API_KEY=sk-secret\n")
    assert _run(env, pair).returncode != 0
    assert env.read_text() == "OPENROUTER_API_KEY=sk-secret\n"
