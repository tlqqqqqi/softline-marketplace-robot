"""scripts/env_upsert.py: bootstrap's only way to touch .env. It must never drop a line it does not own."""

import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "env_upsert.py"


def _run(env: Path, *pairs: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-I", str(SCRIPT), str(env), *pairs], capture_output=True, text=True)


def test_keeps_secrets_and_comments_and_updates_in_place(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# owner secrets\nOPENROUTER_API_KEY=sk-secret\nDATABASE_URL=old\nRECIPIENT=a@b.c\n")
    result = _run(env, "DATABASE_URL=postgresql+asyncpg://x/y", "TEST_DATABASE_URL=postgresql+asyncpg://x/y")
    assert result.returncode == 0, result.stderr
    assert env.read_text().splitlines() == [
        "# owner secrets",
        "OPENROUTER_API_KEY=sk-secret",
        "DATABASE_URL=postgresql+asyncpg://x/y",
        "RECIPIENT=a@b.c",
        "TEST_DATABASE_URL=postgresql+asyncpg://x/y",
    ]
    assert "sk-secret" not in result.stdout + result.stderr


def test_creates_missing_file(tmp_path):
    env = tmp_path / ".env"
    assert _run(env, "DATABASE_URL=u").returncode == 0
    assert env.read_text() == "DATABASE_URL=u\n"


def test_refuses_to_write_secret_keys(tmp_path):
    env = tmp_path / ".env"
    env.write_text("OPENROUTER_API_KEY=sk-secret\n")
    result = _run(env, "OPENROUTER_API_KEY=")
    assert result.returncode != 0
    assert env.read_text() == "OPENROUTER_API_KEY=sk-secret\n"


def test_handles_export_prefix_and_spaces(tmp_path):
    env = tmp_path / ".env"
    env.write_text("export DATABASE_URL = old\nKEEP=1\n")
    assert _run(env, "DATABASE_URL=new").returncode == 0
    assert env.read_text() == "DATABASE_URL=new\nKEEP=1\n"
