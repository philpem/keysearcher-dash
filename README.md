# keysearcher-dash

Control plane, worker API and dashboard for the distributed CMD05 key search.
The CPU vertical slice provides campaign administration, anonymous bearer-
authenticated nodes, executor benchmarks, transactional allocation, heartbeats,
durable lease recovery, immutable traversal schedules, private server-side
candidate verification, trusted completion accounting and a disclosure-safe
public status page.

The public site introduces the project, explains how to join and provides exact
validated progress, current and historical-peak search rates, active executors,
and accepted contributor effort. A node is omitted until its first accepted
result. Owners may provide a public name and description; otherwise only the
first eight and last four characters of the node UUID are shown. Administrators
can apply a separate name override without destroying the owner's choice.
Candidate key bytes remain withheld.

Administration uses explicit, audited Flask CLI commands over SSH. A worker can
issue its owner a one-time secret browser link for editing that node's public
profile; UUIDs alone never authorize changes. Use `node-profile-name-set` and
`node-profile-name-clear` to install or remove an administrator name override.

## Documentation

- [Campaign administration](docs/campaign-administration.md) covers test and
  recovery campaigns, trusted executors, integrity monitoring, candidate
  handling and the production launch checklist.
- [DigitalOcean deployment](docs/deployment-digitalocean.md) covers host
  bootstrap, secrets, automatic deployment, Prometheus/Grafana observability,
  backup, restore and rollback.
- [Worker execution and distribution](docs/worker-execution.md) specifies the
  CPU, GPU and FPGA architecture, automatic discovery and release packaging.
- [Initial deployment journal](docs/deployment-journal-2026-12-12.md) records
  the production rehearsals, faults found and qualification evidence.
- [Worker API specification](openapi/worker-v1.yaml) defines the HTTP contract.

The OpenAPI document accepts bounded lowercase backend identifiers rather than
enumerating provider implementations. This lets qualification branches retain
independent protocol and reputation identities without requiring a dashboard
release for every provider. Administration remains an explicit, audited CLI
operation; see the campaign guide for local and production commands.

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

CI checks out the pinned public `vendor/keysearcher` revision while building the
reference verifier and interoperability worker. The production host receives
only the completed dashboard image.

## Verification

```sh
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

The lease and concurrent-allocation tests require a disposable PostgreSQL
database. Set `KEYSEARCHER_DATABASE_URL` to that test database before running
pytest; the fixture clears its application tables between tests. Never point the
test suite at a development or production database.

CI also builds the pinned C++ client and runs it over loopback against the real
Flask and PostgreSQL stack. To include that interoperability test locally, build
the submodule with `KEYSEARCHER_BUILD_WORKER=ON` and set
`KEYSEARCHER_WORKER_BINARY` to the resulting `keysearcher_worker` executable.
The test skips when that variable is absent.

The campaign guide contains the longer-running Campaign A rehearsal and the
deliberately incorrect API simulator. Run both only against an explicitly
bounded test campaign and disposable test database.

The application exposes `/health/live` for process liveness and `/health/ready`
for database readiness. Neither endpoint returns configuration or exception
details. An optional `/metrics` endpoint provides aggregate campaign progress and
bounded per-active-node Prometheus metrics. It is disabled unless a dedicated
bearer token is configured; see the deployment runbook for the external HTTPS
scrape configuration.

Every response disables caching and carries restrictive content, framing,
cross-origin, referrer, permission and transport-security policies. The worker
API has bounded per-source, per-credential and new-node-registration fixed
windows. A matching existing node may recover after the creation quota is
exhausted, while malformed, conflicting and genuinely new registrations remain
limited. These in-process limits are defense in depth and apply independently in
each Gunicorn process; host and provider controls remain responsible for blocking
sustained volumetric traffic. Production trusts one forwarded source/protocol hop
because Compose exposes the application only to the Caddy container.
