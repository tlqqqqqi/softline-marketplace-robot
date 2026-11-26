"""scripts/stand_init.sh: alembic upgrade head, then the catalog loader when its module exists; rerunnable."""

import os
import subprocess
import textwrap
from pathlib import Path

import pytest
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "stand_init.sh"


def _run(env_extra, database_url):
    env = {**os.environ, "DATABASE_URL": database_url, **env_extra}
    return subprocess.run(["bash", str(SCRIPT)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)


@pytest.fixture
async def at_head(engine):
    async with engine.connect() as conn:
        return (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()


async def test_migrates_then_runs_the_loader_and_is_rerunnable(at_head, database_url, tmp_path):
    marker = tmp_path / "loaded.txt"
    (tmp_path / "fake_loader.py").write_text(textwrap.dedent(f"""
        if __name__ == "__main__":
            with open({str(marker)!r}, "a") as f:
                f.write("x")
    """))
    extra = {"CATALOG_LOADER_MODULE": "fake_loader", "PYTHONPATH": str(tmp_path)}
    for _ in range(2):
        done = _run(extra, database_url)
        assert done.returncode == 0, done.stderr + done.stdout
    assert marker.read_text() == "xx"
    assert "catalog" in done.stdout


async def test_without_the_loader_module_it_only_migrates(at_head, database_url):
    done = _run({"CATALOG_LOADER_MODULE": "mprobot.no_such_catalog.load"}, database_url)
    assert done.returncode == 0, done.stderr + done.stdout
    assert "skipped" in done.stdout


async def test_a_failing_loader_fails_the_script(at_head, database_url, tmp_path):
    (tmp_path / "bad_loader.py").write_text("raise SystemExit(3)\n")
    done = _run({"CATALOG_LOADER_MODULE": "bad_loader", "PYTHONPATH": str(tmp_path)}, database_url)
    assert done.returncode != 0
