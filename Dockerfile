# syntax=docker/dockerfile:1.7
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.5.11 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

FROM python:3.12-slim
ARG VERSION=dev
LABEL org.opencontainers.image.title="Codebase Cartographer" \
      org.opencontainers.image.source="https://github.com/MandeepSingh-14/codebase-atlas" \
      org.opencontainers.image.version="${VERSION}"
RUN useradd --system --uid 10001 --create-home app && mkdir /repos /data && chown app /repos /data
WORKDIR /app
COPY --from=build --chown=app /app /app
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    CODEMAP_LOCAL_ROOT=/repos \
    CODEMAP_DB=/data/atlas.db
USER app
EXPOSE 8767
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8767/api/health', timeout=2).status == 200 else 1)"
# One process: job queue and rate limiter are in memory; analyses persist in SQLite.
CMD ["uvicorn", "codemap.api:app", "--host", "0.0.0.0", "--port", "8767", "--proxy-headers", "--workers", "1", "--no-access-log"]
