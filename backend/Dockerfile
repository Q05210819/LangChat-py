# syntax=docker/dockerfile:1
# Single FastAPI image used by api, migrate and init services. One uvicorn worker by default.
FROM python:3.12-slim

# Pinned tool version; runtime dependencies come from uv.lock.
RUN pip install --no-cache-dir uv==0.11.25

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev --no-install-project

COPY alembic.ini ./
COPY migrations ./migrations
COPY app ./app

RUN useradd --create-home --uid 10001 langchat \
    && mkdir -p /data/files \
    && chown -R langchat:langchat /app /data/files
USER langchat

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", \
     "--workers", "1", "--proxy-headers", "--forwarded-allow-ips", "*"]
