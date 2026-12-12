FROM ghcr.io/astral-sh/uv:0.12.1@sha256:cf4eedcaa81655197f625739489effcbe71b61ceb1506f332c3facae5deceded AS uv

FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

COPY --from=uv /uv /usr/local/bin/uv

RUN groupadd --system --gid 10001 keysearcher \
    && useradd --system --uid 10001 --gid keysearcher \
       --home-dir /app --no-create-home keysearcher

WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE alembic.ini ./
COPY src ./src
COPY migrations ./migrations
COPY openapi ./openapi
RUN uv sync --frozen --no-dev --no-editable

USER keysearcher
EXPOSE 8000

CMD ["/app/.venv/bin/gunicorn", "--bind=0.0.0.0:8000", "--workers=2", "--threads=2", "--access-logfile=-", "keysearcher_dash.wsgi:application"]
