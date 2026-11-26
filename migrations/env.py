import asyncio
import os
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from dotenv import dotenv_values
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

import mprobot.db.models  # noqa: F401  (populate Base.metadata)
from mprobot.db.base import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# The URL comes from the environment, never the .ini. Fallback: this checkout's .env, where
# scripts/bootstrap.sh records the per-checkout database. An explicitly exported EMPTY value fails
# instead of silently migrating whatever .env points at.
_db_url = (
    os.environ["DATABASE_URL"]
    if "DATABASE_URL" in os.environ
    else dotenv_values(Path(__file__).resolve().parents[1] / ".env").get("DATABASE_URL")
)
if not _db_url:
    raise RuntimeError("DATABASE_URL is not set (env or .env); run scripts/bootstrap.sh")
config.set_main_option("sqlalchemy.url", _db_url.replace("%", "%%"))

target_metadata = Base.metadata
_opts = dict(target_metadata=target_metadata, compare_type=True, compare_server_default=True)


def run_migrations_offline() -> None:
    context.configure(url=_db_url, literal_binds=True, dialect_opts={"paramstyle": "named"}, **_opts)
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, **_opts)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}), prefix="sqlalchemy.", poolclass=pool.NullPool
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_async_migrations())
