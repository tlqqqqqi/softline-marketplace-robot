#!/usr/bin/env bash
# Stand start: migrate the database to head, then load the store catalog into catalog_skus when the
# loader module is there (`python -m mprobot.catalog.load`, reads CATALOG_JSONL). Safe to rerun: alembic
# is a no-op at head and the loader upserts. Run from the repo root (or /app in the image).
#   DATABASE_URL            target database (else this checkout's .env, as alembic's env.py reads it)
#   CATALOG_LOADER_MODULE   loader module (default mprobot.catalog.load); missing -> step skipped
set -euo pipefail

cd "$(dirname "$0")/.."
LOADER=${CATALOG_LOADER_MODULE:-mprobot.catalog.load}

if command -v alembic >/dev/null 2>&1 && [[ -z "${STAND_USE_UV:-}" ]]; then
  RUN=(env)  # a no-op prefix (bash 3.2 treats an empty array as unset under set -u)
else
  RUN=(uv run --frozen --no-sync)
fi

echo "== alembic upgrade head"
"${RUN[@]}" alembic upgrade head

has_loader=$("${RUN[@]}" python - "$LOADER" <<'PY'
import importlib.util, sys
try:
    print("yes" if importlib.util.find_spec(sys.argv[1]) else "no")
except ModuleNotFoundError:
    print("no")
PY
)

if [[ "$has_loader" == "yes" ]]; then
  echo "== catalog: python -m $LOADER"
  "${RUN[@]}" python -m "$LOADER"
else
  echo "== catalog: $LOADER not present, skipped"
fi
