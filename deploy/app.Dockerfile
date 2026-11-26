# App image for the local stand: web (uvicorn), migrate (alembic) and, until lane 14's
# deploy/worker.Dockerfile (LibreOffice for PDF) lands, the worker too.
# Build from the repo root: docker build -f deploy/app.Dockerfile .
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.10.7 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PYTHONUNBUFFERED=1 \
    PATH=/app/.venv/bin:$PATH \
    DATA_DIR=/data

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY mprobot ./mprobot
COPY migrations ./migrations
COPY certs ./certs
COPY alembic.ini ./
RUN uv sync --frozen --no-dev \
    && groupadd --system --gid 10001 mprobot \
    && useradd --system --uid 10001 --gid mprobot --home-dir /app --no-create-home --shell /usr/sbin/nologin mprobot \
    && mkdir -p /data && chown mprobot:mprobot /data && chmod 0750 /data

# a fresh named volume mounted at /data copies this ownership; /app stays root-owned and read-only for the app
USER 10001:10001

CMD ["uvicorn", "mprobot.web.app:app", "--host", "0.0.0.0", "--port", "8000"]
