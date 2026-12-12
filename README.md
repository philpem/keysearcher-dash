# keysearcher-dash

Control plane, worker API and dashboard for the distributed CMD05 key search.
The CPU vertical slice provides campaign administration, anonymous bearer-
authenticated nodes, executor benchmarks, transactional allocation, heartbeats,
private server-side candidate verification, trusted completion accounting and a
disclosure-safe public status page.

## Local setup

Python 3.12, [uv](https://docs.astral.sh/uv/), Docker and the Docker Compose
plugin are required.

```sh
docker compose up -d database
uv sync
cmake -S vendor/keysearcher -B vendor/keysearcher/build \
  -DKEYSEARCHER_WARNINGS_AS_ERRORS=ON -DBUILD_TESTING=OFF \
  -DKEYSEARCHER_BUILD_WORKER=OFF
cmake --build vendor/keysearcher/build \
  --target keysearcher_reference_shared --parallel
export KEYSEARCHER_DATABASE_URL='postgresql+psycopg://keysearcher:keysearcher-dev@127.0.0.1:5432/keysearcher'
export KEYSEARCHER_SECRET_KEY='development-only-change-me'
export KEYSEARCHER_NODE_CREDENTIAL_PEPPER='development-pepper-change-me'
uv run alembic upgrade head
uv run flask --app keysearcher_dash run --debug
```

The development database password is intentionally local-only. Production must
provide independent generated secrets and must never use values from
`compose.yaml`.

While both repositories are private, CI obtains `vendor/keysearcher` through the
dedicated read-only `KEYSEARCHER_SUBMODULE_DEPLOY_KEY` repository secret. The
production host receives only the completed image and never receives this key.

## Verification

```sh
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

The application exposes `/health/live` for process liveness and `/health/ready`
for database readiness. Neither endpoint returns configuration or exception
details.

## Create a bounded test campaign

Campaign configuration is entered through the Flask CLI so the early deployment
has no browser administration attack surface. Group endpoints are decimal at the
CLI boundary; verify any hexadecimal-to-decimal conversion before activation.

```sh
uv run flask --app keysearcher_dash campaign-create \
  --slug known-key --name 'Known-key test' --kind test \
  --target d79f844a0369d048 \
  --first-group 5090331686 --end-group 5090331688 \
  --work-seconds 1
uv run flask --app keysearcher_dash campaign-activate known-key
uv run flask --app keysearcher_dash executor-trust EXECUTOR_UUID
```

Only one campaign can be active. A trusted project-controlled executor's complete
result is authoritative for coverage; contributor results remain evidence until
the milestone-3 audit and quorum policy validates them. Verified candidate bytes
are retained privately and the public `/` page reports only that a withheld
candidate exists.
