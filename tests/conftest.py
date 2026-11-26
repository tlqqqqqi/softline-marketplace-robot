"""Async Postgres fixtures.

The URL comes from TEST_DATABASE_URL, then DATABASE_URL (process env first, then this checkout's
.env written by scripts/bootstrap.sh). Only a local database on the shared dev server
(127.0.0.1|localhost:5433) is accepted, because the session fixture drops the public schema.

Pure tests never touch Postgres: the schema reset is a dependency of `engine` only.
"""

import asyncio
import os
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from dotenv import dotenv_values
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from mprobot.db.session import make_engine

PROJECT_ROOT = Path(__file__).resolve().parents[1]
_ENV_FILE = dotenv_values(PROJECT_ROOT / ".env")


def _resolve(name: str) -> str | None:
    return os.environ.get(name) or _ENV_FILE.get(name)


URL = _resolve("TEST_DATABASE_URL") or _resolve("DATABASE_URL")


def assert_disposable_db(url: str | None) -> None:
    if not url:
        raise RuntimeError("no TEST_DATABASE_URL/DATABASE_URL: run scripts/bootstrap.sh first")
    parts = urlsplit(url)
    if parts.hostname not in {"127.0.0.1", "localhost"} or parts.port != 5433:
        raise RuntimeError(
            f"refusing destructive DB tests against host={parts.hostname!r} port={parts.port!r}: "
            "only the local dev server on 5433 is allowed"
        )


@pytest.fixture(scope="session")
def database_url() -> str:
    assert_disposable_db(URL)
    return URL


@pytest.fixture(scope="session")
def _schema_at_head(database_url):
    """Drop and recreate the public schema, then `alembic upgrade head`, once per session."""

    async def _reset() -> None:
        engine = make_engine(database_url)
        async with engine.begin() as conn:
            await conn.execute(text("DROP SCHEMA public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
        await engine.dispose()

    asyncio.run(_reset())
    result = subprocess.run(
        ["uv", "run", "alembic", "upgrade", "head"],
        cwd=PROJECT_ROOT,
        env={**os.environ, "DATABASE_URL": database_url},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, "alembic upgrade head failed:\n" + result.stdout + result.stderr
    yield


@pytest.fixture
async def engine(_schema_at_head, database_url):
    eng = make_engine(database_url)
    yield eng
    await eng.dispose()


@pytest.fixture
async def session_factory(engine):
    """Real commits (the runner commits per page); every table is truncated after the test."""
    yield async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        tables = (await conn.execute(text(
            "SELECT string_agg(quote_ident(tablename), ', ') FROM pg_tables "
            "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
        ))).scalar_one()
        await conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))


@pytest.fixture
async def db_session(engine):
    """Session on an outer transaction that always rolls back."""
    async with engine.connect() as conn:
        trans = await conn.begin()
        session = async_sessionmaker(bind=conn, expire_on_commit=False)()
        try:
            yield session
        finally:
            await session.close()
            if trans.is_active:
                await trans.rollback()
