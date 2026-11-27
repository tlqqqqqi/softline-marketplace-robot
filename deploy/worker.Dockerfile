# Worker image: the pipeline worker plus headless LibreOffice for КП DOCX -> PDF.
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
