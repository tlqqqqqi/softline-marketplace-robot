"""Async Postgres fixtures.

The URL comes ONLY from TEST_DATABASE_URL (process env first, then this checkout's .env, written by
scripts/bootstrap.sh); there is no fallback to DATABASE_URL. Because the session fixture drops the
public schema, only a local database on the shared dev server (127.0.0.1|localhost:5433) whose
name ends in `_test` is accepted.

Pure tests never touch Postgres: the schema reset is a dependency of `engine` only.
"""

import asyncio
import ipaddress
import os
import socket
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


def resolve_test_url(environ, env_file) -> str | None:
    return environ.get("TEST_DATABASE_URL") or env_file.get("TEST_DATABASE_URL")


URL = resolve_test_url(os.environ, _ENV_FILE)


def assert_disposable_db(url: str | None) -> None:
    if not url:
        raise RuntimeError("no TEST_DATABASE_URL: run scripts/bootstrap.sh first")
    parts = urlsplit(url)
    name = parts.path.lstrip("/")
    if parts.hostname not in {"127.0.0.1", "localhost"} or parts.port != 5433 or not name.endswith("_test"):
        raise RuntimeError(
            f"refusing destructive DB tests against host={parts.hostname!r} port={parts.port!r} db={name!r}: "
            "only a local *_test database on 127.0.0.1:5433 is allowed"
        )


# --- network guard -------------------------------------------------------------------------------
# Tests never reach the internet: a plugin that slips past its fixtures (e.g. a Worker built with the
# default descriptors) fails loudly instead of collecting live. Loopback and unix sockets stay open
# (Postgres, local catchers). Mark a test `allow_network` only for a deliberate, owner-approved run.

_LOCAL_NAMES = {"localhost", "localhost.localdomain"}


def _is_local_host(host) -> bool:
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode()
    host = str(host).strip("[]")
    if host in _LOCAL_NAMES:
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


class NetworkBlocked(RuntimeError):
    pass


_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex
_real_getaddrinfo = socket.getaddrinfo


def _check_address(sock, address):
    if sock.family in (socket.AF_INET, socket.AF_INET6) and not _is_local_host(address[0]):
        raise NetworkBlocked(f"test tried to open a network connection to {address!r}")


def _guarded_connect(self, address):
    _check_address(self, address)
    return _real_connect(self, address)


def _guarded_connect_ex(self, address):
    _check_address(self, address)
    return _real_connect_ex(self, address)


def _guarded_getaddrinfo(host, *args, **kwargs):
    if not _is_local_host(host):
        raise NetworkBlocked(f"test tried to resolve {host!r}")
    return _real_getaddrinfo(host, *args, **kwargs)


def pytest_configure(config):
    config.addinivalue_line("markers", "allow_network: the test may open non-loopback connections")


@pytest.fixture(autouse=True)
def _block_network(request, monkeypatch):
    if request.node.get_closest_marker("allow_network"):
        yield
        return
    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", _guarded_connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", _guarded_getaddrinfo)
    yield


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
