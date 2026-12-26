FROM ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 AS uv

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS verifier-build

RUN apt-get update \
    && apt-get install --yes --no-install-recommends cmake g++ ninja-build \
    && rm -rf /var/lib/apt/lists/*
COPY vendor/keysearcher /source/keysearcher
RUN cmake -S /source/keysearcher -B /build -G Ninja \
        -DKEYSEARCHER_WARNINGS_AS_ERRORS=ON -DBUILD_TESTING=OFF \
        -DKEYSEARCHER_BUILD_WORKER=OFF \
    && cmake --build /build --target keysearcher_reference_shared --parallel

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    KEYSEARCHER_REFERENCE_LIBRARY=/app/lib/libkeysearcher_reference.so

COPY --from=uv /uv /usr/local/bin/uv

RUN groupadd --system --gid 10001 keysearcher \
    && useradd --system --uid 10001 --gid keysearcher \
       --home-dir /app --no-create-home keysearcher

WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE alembic.ini ./
COPY src ./src
COPY migrations ./migrations
COPY openapi ./openapi
COPY --from=verifier-build /build/libkeysearcher_reference.so ./lib/
RUN uv sync --frozen --no-dev --no-editable

USER keysearcher
EXPOSE 8000

CMD ["/app/.venv/bin/gunicorn", "--bind=0.0.0.0:8000", "--workers=2", "--threads=2", "--access-logfile=-", "keysearcher_dash.wsgi:application"]
