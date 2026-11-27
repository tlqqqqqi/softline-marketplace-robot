# Worker image: the pipeline worker plus headless LibreOffice (КП DOCX -> PDF) and headless Chromium (browser sources).
# Build from the repo root: docker build -f deploy/worker.Dockerfile -t mprobot-worker .
FROM python:3.12-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    HOME=/tmp

# LibreOffice Writer without the GUI; DejaVu/Liberation/Carlito cover Cyrillic and stand in for
# Tahoma/Arial/Calibri used by the КП template.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libreoffice-writer-nogui fonts-dejavu fonts-liberation fonts-crosextra-carlito fontconfig \
    && rm -rf /var/lib/apt/lists/*
COPY deploy/kp-fonts.conf /etc/fonts/local.conf
RUN fc-cache -f && fc-match Tahoma | grep -q Liberation

COPY --from=ghcr.io/astral-sh/uv:0.10.7 /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
# Headless Chromium for the browser-only sources (RTS search, Закупки360 cookie). Installed as root into a shared
# path so the unprivileged runtime user finds it; this layer depends only on the playwright version in uv.lock.
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN /app/.venv/bin/python -m playwright install --with-deps chromium \
    && test -n "$(find /ms-playwright -name chrome -o -name chrome-headless-shell | head -1)"
COPY alembic.ini ./
COPY migrations ./migrations
COPY mprobot ./mprobot
COPY certs ./certs
RUN uv sync --frozen --no-dev \
    && useradd --system --uid 10001 --home-dir /app mprobot \
    && mkdir -p /app/var && chown -R mprobot /app/var

USER mprobot
ENV PATH="/app/.venv/bin:$PATH"
CMD ["python", "-m", "mprobot.worker"]
