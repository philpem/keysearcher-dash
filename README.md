# keysearcher-dash

Control plane, worker API and dashboard for the distributed CMD05 key search.
This initial foundation provides secure application configuration, database
ownership, liveness/readiness probes, the first campaign migration and the
versioned worker API contract.

## Local setup

Python 3.12, [uv](https://docs.astral.sh/uv/), Docker and the Docker Compose
plugin are required.

```sh
docker compose up -d database
uv sync
export KEYSEARCHER_DATABASE_URL='postgresql+psycopg://keysearcher:keysearcher-dev@127.0.0.1:5432/keysearcher'
export KEYSEARCHER_SECRET_KEY='development-only-change-me'
uv run alembic upgrade head
uv run flask --app keysearcher_dash run --debug
```

The development database password is intentionally local-only. Production must
provide independent generated secrets and must never use values from
`compose.yaml`.

## Verification

```sh
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

The application exposes `/health/live` for process liveness and `/health/ready`
for database readiness. Neither endpoint returns configuration or exception
details.
