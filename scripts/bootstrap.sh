#!/usr/bin/env bash
# Bootstrap this checkout (main or a worktree) against the shared dev Postgres on 127.0.0.1:5433.
#
#   scripts/bootstrap.sh          start Postgres if needed, create this checkout's database,
#                                 set DATABASE_URL/TEST_DATABASE_URL in .env, uv sync, migrate
#   scripts/bootstrap.sh --drop   drop this checkout's database (before removing a worktree)
#
# The database name comes from the checkout directory name plus a hash of its path, so parallel
# worktrees never share a database. .env is only ever edited in place by scripts/env_upsert.py,
# which keeps every other line (the owner's secrets) untouched and never prints values.
set -euo pipefail

ROOT=$(pwd -P)
[[ -f "$ROOT/pyproject.toml" && -f "$ROOT/docker-compose.dev.yml" ]] || {
  echo "bootstrap.sh: run from the checkout root" >&2; exit 1; }

SLUG=$(basename "$ROOT" | tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9_\n' '_' | cut -c1-40)
HASH=$(printf '%s' "$ROOT" | cksum | cut -d' ' -f1)
DB="mp_${SLUG%_}_${HASH: -6}"
DB_URL="postgresql+asyncpg://mprobot:mprobot@127.0.0.1:5433/$DB"
COMPOSE=(docker compose -f "$ROOT/docker-compose.dev.yml")

psql_admin() { "${COMPOSE[@]}" exec -T postgres psql -U mprobot -d postgres -v ON_ERROR_STOP=1 -tAc "$1"; }

if [[ "${1:-}" == "--drop" ]]; then
  psql_admin "DROP DATABASE IF EXISTS \"$DB\" WITH (FORCE)" >/dev/null
  echo "dropped database $DB"
  exit 0
fi

echo "-> Postgres 17 on 127.0.0.1:5433 (compose project mprobot-dev)"
if ! "${COMPOSE[@]}" exec -T postgres pg_isready -U mprobot -q 2>/dev/null; then
  "${COMPOSE[@]}" up -d --wait >/dev/null 2>&1 || "${COMPOSE[@]}" up -d
fi
for i in $(seq 120); do
  "${COMPOSE[@]}" exec -T postgres pg_isready -U mprobot -q 2>/dev/null && break
  [[ $i == 120 ]] && { echo "bootstrap.sh: Postgres did not start in 60s" >&2; exit 1; }
  sleep 0.5
done
# pg_isready can pass during the image's init restart; wait until a real query works
for i in $(seq 60); do psql_admin "SELECT 1" >/dev/null 2>&1 && break; sleep 0.5; done

echo "-> database $DB"
if [[ -z "$(psql_admin "SELECT 1 FROM pg_database WHERE datname = '$DB'")" ]]; then
  psql_admin "CREATE DATABASE \"$DB\"" >/dev/null
fi

echo "-> .env (DATABASE_URL, TEST_DATABASE_URL; other lines kept)"
python3 -I "$ROOT/scripts/env_upsert.py" "$ROOT/.env" "DATABASE_URL=$DB_URL" "TEST_DATABASE_URL=$DB_URL"

echo "-> uv sync --frozen"
uv sync --frozen -q

echo "-> alembic upgrade head"
DATABASE_URL="$DB_URL" uv run alembic upgrade head

echo "ready: database $DB. Tests: uv run pytest -q"
