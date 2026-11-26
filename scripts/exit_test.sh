#!/usr/bin/env bash
# Wave 0 exit test, end to end, from a fresh worktree of a committed ref (default: current branch):
#   uv sync --frozen -> bootstrap (own database on the shared dev Postgres) -> alembic upgrade head
#   from empty -> collect the fixture page twice (tests/test_exit.py) -> ruff -> full pytest.
# The worktree and its database are removed afterwards. Usage: scripts/exit_test.sh [ref]
set -euo pipefail

REPO=$(git rev-parse --show-toplevel)
REF=${1:-$(git -C "$REPO" rev-parse --abbrev-ref HEAD)}
BASE=$(mktemp -d "${TMPDIR:-/tmp}/mprobot-exit.XXXXXX")
WT="$BASE/wt"

cleanup() {
  if [[ -d "$WT" ]]; then
    (cd "$WT" && scripts/bootstrap.sh --drop >/dev/null 2>&1) || true
    git -C "$REPO" worktree remove --force "$WT" >/dev/null 2>&1 || true
  fi
  rm -rf "$BASE"
}
trap cleanup EXIT

echo "== worktree of $REF at $WT"
git -C "$REPO" worktree add --detach "$WT" "$REF" >/dev/null
cd "$WT"

echo "== uv sync --frozen"
uv sync --frozen -q

echo "== bootstrap (database, .env, migrate from empty)"
scripts/bootstrap.sh

echo "== alembic: head reached"
uv run alembic current 2>/dev/null | tail -1

echo "== exit test: collect the fixture page twice"
uv run pytest -q tests/test_exit.py

echo "== ruff"
uv run ruff check mprobot tests

echo "== full test suite"
uv run pytest -q

echo "EXIT TEST PASSED"
