FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.12 /uv /uvx /bin/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    UV_PYTHON_DOWNLOADS=never \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# Minimal system dependencies (TLS certificates and timezone data)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

# Install third-party dependencies first for optimal Docker layer caching
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --no-install-project

# Copy application source and install the project into .venv
COPY app ./app
RUN uv sync --frozen --no-dev

# Create an unprivileged runtime user and grant ownership only to writable data/locale dirs
RUN groupadd --system --gid 10001 appuser \
    && useradd --system --uid 10001 --gid appuser --create-home --home-dir /home/appuser --shell /usr/sbin/nologin appuser \
    && mkdir -p /app/data/media_cache /app/data/i18n /app/locales \
    && chown -R appuser:appuser /app/data /app/locales

USER appuser

EXPOSE 8080

CMD ["python", "-m", "app.main"]
