# keysearcher-dash

Control plane, worker API and dashboard for the distributed CMD05 key search.
The CPU vertical slice provides campaign administration, anonymous bearer-
authenticated nodes, executor benchmarks, transactional allocation, heartbeats,
durable lease recovery, immutable traversal schedules, private server-side
candidate verification, trusted completion accounting and a disclosure-safe
public status page.

The public page shows exact validated progress, current and historical-peak
active executors, and accepted contributor effort. A node is omitted until its
first accepted result. Opt-in public names are displayed when configured;
otherwise only the first eight and last four characters of its UUID are shown.
Candidate key bytes remain withheld.

Administration uses explicit, audited Flask CLI commands over SSH. The browser
surface is public and read-only, avoiding a second administrator authentication
and mutation boundary for the initial single-operator deployment.

The target CPU, GPU and FPGA executor architecture, automatic GPU discovery and
ELF/AppImage distribution model are specified in
[`docs/worker-execution.md`](docs/worker-execution.md). The OpenAPI document
continues to describe only backend kinds implemented by the live server.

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

The lease and concurrent-allocation tests require a disposable PostgreSQL
database. Set `KEYSEARCHER_DATABASE_URL` to that test database before running
pytest; the fixture clears its application tables between tests. Never point the
test suite at a development or production database.

CI also builds the pinned C++ client and runs it over loopback against the real
Flask and PostgreSQL stack. To include that interoperability test locally, build
the submodule with `KEYSEARCHER_BUILD_WORKER=ON` and set
`KEYSEARCHER_WORKER_BINARY` to the resulting `keysearcher_worker` executable.
The test skips when that variable is absent.

Campaign A is the explicit, longer-running pre-production rehearsal. It creates
a bounded 256-fibre known-key campaign, registers and trusts two independent CPU
workers, performs concurrent allocation over HTTP, then completes and discloses
the verified result through the administrator CLI. It never mutates or inspects
the database directly after campaign activation. Run it only against the
disposable test database; the test fixture clears application tables:

```sh
KEYSEARCHER_RUN_STAGING=1 \
KEYSEARCHER_WORKER_BINARY=vendor/keysearcher/build/keysearcher_worker \
KEYSEARCHER_DATABASE_URL="$TEST_DATABASE_URL" \
  uv run pytest -q \
    tests/test_real_worker.py::test_staging_campaign_a_two_trusted_workers
```

The staging gate is disabled during the ordinary test suite and must be enabled
deliberately with `KEYSEARCHER_RUN_STAGING=1`.

The deliberately incorrect API simulator can exercise qualification rejection
against a deployed test campaign. Remote use requires HTTPS and the exact
campaign UUID returned by `campaign-status`; it verifies that UUID before
submitting false evidence and never prints its temporary bearer credential:

```sh
uv run python tests/support/api_worker_simulator.py \
  --server https://keysearcher.example \
  --expected-campaign-id TEST_CAMPAIGN_UUID
```

Never run the simulator while a recovery campaign is active. Its purpose is to
submit a known false negative during an explicitly bounded staging campaign.

The application exposes `/health/live` for process liveness and `/health/ready`
for database readiness. Neither endpoint returns configuration or exception
details.

Every response disables caching and carries restrictive content, framing,
cross-origin, referrer, permission and transport-security policies. The worker
API has bounded per-source, per-credential and anonymous-registration fixed
windows. These in-process limits are defense in depth and apply independently in
each Gunicorn process; host and provider controls remain responsible for blocking
sustained volumetric traffic. Production trusts one forwarded source/protocol hop
because Compose exposes the application only to the Caddy container.

## Create a bounded test campaign

Campaign configuration is entered through the Flask CLI so the early deployment
has no browser administration attack surface. Group endpoints are decimal at the
CLI boundary; verify any hexadecimal-to-decimal conversion before activation.

```sh
uv run flask --app keysearcher_dash campaign-create \
  --slug known-key --name 'Known-key test' --kind test \
  --target d79f844a0369d048 \
  --first-group 5090331686 --end-group 5090331688 \
  --work-seconds 1 \
  --traversal-order sequential
uv run flask --app keysearcher_dash campaign-activate known-key
uv run flask --app keysearcher_dash executor-trust EXECUTOR_UUID
```

Only one campaign can be active. A trusted project-controlled executor's complete
result is authoritative for coverage; contributor results remain evidence until
the audit and quorum policy validates them. Verified candidate bytes are retained
privately and the public `/` page reports only that a withheld candidate exists.
The server verifies every reported candidate itself. An administrator then ends
new allocation explicitly with `campaign-complete`; this does not disclose the
key or reject late results from already leased work. Disclosure is a separate
audited decision, and more than one valid collision candidate may be disclosed.

Traversal may be `sequential`, `outside_in`, or `permuted`. The latter generates
a cryptographically random seed at activation unless `--traversal-seed` supplies
a reproducible 32-byte hexadecimal value. Every policy compiles once into
candidate-balanced contiguous shards, so workers still execute ordinary ranges
without per-key traversal overhead. The stored schedule hash commits to the
ordered ranges and policy inputs.

Run `flask --app keysearcher_dash lease-expire` from periodic host maintenance to
mark overdue leases explicitly. Allocation also performs this transition in its
own transaction before preferring abandoned work for reassignment. A late result
remains admissible, and authoritative duplicate completions increase exact
coverage only once.

The initial executor benchmark sizes work toward the campaign's requested
duration. Successful completions lasting at least five seconds refine that rate
with a bounded moving average, allowing CPU, CUDA and FPGA executors to converge
on similarly timed work without allowing one timing report to create an extreme
next assignment. Short qualification and test jobs do not affect the estimate.

Before an executor configuration receives campaign work, the server issues two
small known-answer diagnostics in random order: one range containing a known
candidate and one known-empty range. The client runs these through its selected
CPU, CUDA or FPGA backend and must report both the expected outcome and exact
candidate. A worker, backend/kernel version or configuration-fingerprint change
clears the benchmark, advances a configuration generation and requires both
diagnostics again. A failed result blocks that generation. Diagnostic evidence,
including its backend version and configuration fingerprint, is stored
separately from campaign coverage, reputation and contributor statistics.

The worker version, backend version and configuration fingerprint are
unauthenticated client claims. They are useful for grouping fault reports and
triggering diagnostics after an operator changes a worker, but they cannot prove
which binary or hardware is running and must never grant trust. Likewise,
known-answer diagnostics detect common software and hardware faults; a malicious
client can recognize or fabricate them, so real-work audits remain the integrity
control for contributor negatives.

## Integrity policy

Trusted project-controlled executors create authoritative results immediately.
Contributor reputation is scoped to the node, backend kind and worker version;
changing a claimed build starts a separate probation profile. A contributor must
match three previously validated work units before receiving primary work. These
qualification and later audit assignments have the same API payload as ordinary
work.

A candidate accepted by the server's reference verifier immediately prioritizes
its containing WU for a project-controlled rerun, even while the contributor is
still finishing it. The trusted rerun is also indistinguishable on the worker
API, and normal campaign allocation continues in parallel.

After qualification, building profiles receive a 10% scripted-random audit rate
and established profiles receive 5%. The random provider is injectable only as
application configuration for deterministic tests. Contributor disagreement
freezes a work unit until a trusted executor resolves it; contributor majority
cannot resolve the dispute. A mismatch resets only the responsible build profile
and quarantines its accepted work since its prior successful audit. Validation,
reputation, quarantine, trust and revocation transitions are retained as
append-only events.

This is probabilistic protection, not proof that every negative result is true. A
selective false negative on a WU that is not chosen for audit can remain
undetected. The public progress total therefore means policy-validated coverage,
not independently recomputed coverage. Operators should seed at least three
short trusted WUs before inviting contributor nodes; otherwise probationary nodes
correctly receive no work.

Security-sensitive CLI operations are explicit and audited:

```sh
uv run flask --app keysearcher_dash campaign-list
uv run flask --app keysearcher_dash campaign-status CAMPAIGN_SLUG
uv run flask --app keysearcher_dash campaign-pause CAMPAIGN_SLUG
uv run flask --app keysearcher_dash campaign-reconcile-coverage CAMPAIGN_SLUG
uv run flask --app keysearcher_dash campaign-resume CAMPAIGN_SLUG
uv run flask --app keysearcher_dash campaign-cancel CAMPAIGN_SLUG
uv run flask --app keysearcher_dash node-list
uv run flask --app keysearcher_dash executor-list
uv run flask --app keysearcher_dash diagnostic-result-list --executor EXECUTOR_UUID
uv run flask --app keysearcher_dash executor-trust EXECUTOR_UUID
uv run flask --app keysearcher_dash executor-untrust EXECUTOR_UUID
uv run flask --app keysearcher_dash node-revoke NODE_UUID
uv run flask --app keysearcher_dash candidate-list --campaign CAMPAIGN_SLUG
uv run flask --app keysearcher_dash campaign-complete CAMPAIGN_SLUG CANDIDATE_REPORT_UUID
uv run flask --app keysearcher_dash candidate-disclose CANDIDATE_REPORT_UUID
uv run flask --app keysearcher_dash administrative-event-list
uv run flask --app keysearcher_dash validation-event-list --campaign CAMPAIGN_SLUG
```

Both candidate commands reject reports that failed the server's reference
verification. They are safe to repeat with the same report: only the first state
change creates an administrative audit event. Keep a candidate withheld until
the recovery has been independently reviewed and publication is intended.

On the production host, run the same command names through
`/srv/keysearcher/deploy/admin.sh`; it selects the currently deployed immutable
image and executes Flask inside the application container.
