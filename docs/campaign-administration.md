# Campaign administration

This guide covers campaign creation, trusted executor preparation, integrity
monitoring, candidate handling and recovery operations. Administration is
performed through audited Flask CLI commands; the public web interface is
read-only.

Use these commands only from an authenticated administrator shell. CLI access
is equivalent to application administration.

## Command environment

For local development, prefix commands with:

```sh
uv run flask --app keysearcher_dash
```

On the production host, work from `/srv/keysearcher` and use the deployed-image
wrapper instead:

```sh
cd /srv/keysearcher
./deploy/admin.sh
```

For example, these commands show the same campaign data in their respective
environments:

```sh
# Local development
uv run flask --app keysearcher_dash campaign-list

# Production
./deploy/admin.sh campaign-list
```

The production wrapper selects the currently deployed immutable image and
application container. Do not reproduce its Docker Compose arguments manually.

## Safety rules

- Only one campaign can be active.
- Create a campaign as a draft and inspect every immutable field before
  activation.
- New campaigns are private. Publish only a campaign whose public identity and
  statistics have been reviewed.
- Confirm the eight-byte target against its independent source. A valid but
  mistyped target would produce a useless search.
- Trust only project-controlled executors. Client version strings,
  configuration fingerprints and self-test output are not proof of identity.
- Run a fresh encrypted backup and isolated restore test immediately before
  activating the real recovery campaign.
- Keep verified candidates withheld until independent review and any planned
  announcement are complete.
- Never run the fault-injection simulator while a recovery campaign is active.

## Inspect current state

Before creating or changing a campaign, inspect the current campaigns,
executors and audit trail:

```sh
./deploy/admin.sh campaign-list
./deploy/admin.sh executor-list --all --all-campaigns
./deploy/admin.sh administrative-event-list
```

`campaign-list` and `campaign-status` report whether each campaign is public.
The unauthenticated website selects only an explicitly published campaign.
Publication and withdrawal are audited operations:

```sh
./deploy/admin.sh campaign-publish CAMPAIGN_SLUG
./deploy/admin.sh campaign-unpublish CAMPAIGN_SLUG
./deploy/admin.sh administrative-event-list
```

Contributors may save an optional public name and description. Administrators
can replace a displayed name without changing the owner's saved value, then
clear that override to restore the owner's name. These operations are audited:

```sh
./deploy/admin.sh node-profile-name-set NODE_UUID "Replacement public name"
./deploy/admin.sh node-profile-name-clear NODE_UUID
./deploy/admin.sh administrative-event-list
```

Test campaigns remain available to authorized reviewers at `/?test=true` even
while private. If the browser has no valid preview session, the site requests
the password in a small form. The password is submitted in the request body;
the signed browser-session cookie contains only a derived authorization value.
Password attempts are limited per source address. Rotating
`KEYSEARCHER_TEST_ACCESS_KEY` invalidates existing preview sessions.

Use command-specific help when necessary:

```sh
./deploy/admin.sh campaign-create --help
./deploy/admin.sh campaign-status --help
```

## Verify campaign flows locally

Campaign A is the longer-running pre-production rehearsal. It creates a bounded
256-fibre known-key campaign, registers and trusts two independent CPU workers,
performs concurrent allocation over HTTP, then completes and discloses the
verified result through the administrator CLI. It does not mutate or inspect
the database directly after activation.

Run it only against the disposable test database; the fixture clears
application tables:

```sh
KEYSEARCHER_RUN_STAGING=1 \
KEYSEARCHER_WORKER_BINARY=vendor/keysearcher/build/keysearcher_worker \
KEYSEARCHER_DATABASE_URL="$TEST_DATABASE_URL" \
  uv run pytest -q \
    tests/test_real_worker.py::test_staging_campaign_a_two_trusted_workers
```

The staging gate is disabled during the ordinary test suite and requires the
explicit `KEYSEARCHER_RUN_STAGING=1` setting.

The deliberately incorrect API simulator exercises qualification rejection
against a deployed test campaign. Remote use requires HTTPS and the exact
campaign UUID returned by `campaign-status`; the simulator verifies that UUID
before submitting false evidence and never prints its temporary bearer
credential:

```sh
uv run python tests/support/api_worker_simulator.py \
  --server https://keysearcher.example \
  --expected-campaign-id TEST_CAMPAIGN_UUID
```

Never run the simulator while a recovery campaign is active.

## Create a bounded test campaign

Group endpoints at the CLI boundary are decimal. Verify any conversion from a
hexadecimal group number before creating the draft.

```sh
./deploy/admin.sh campaign-create \
  --slug known-key \
  --name Known-key-test \
  --kind test \
  --target d79f844a0369d048 \
  --first-group 5090331686 \
  --end-group 5090331688 \
  --work-seconds 1 \
  --traversal-order sequential

./deploy/admin.sh campaign-status known-key
./deploy/admin.sh campaign-activate known-key
```

Do not publish the staging campaign. Review it through `/?test=true`.

Use shell-safe display names without spaces when commands are sent through a
remote SSH command line. This avoids an additional quoting layer changing the
arguments before the wrapper receives them.

## Prepare the real recovery campaign

### Verify the production host

Run the deployment and backup checks from the production host:

```sh
cd /srv/keysearcher

KEYSEARCHER_IMAGE=$(cat current-image) docker compose \
  --env-file .env -f compose.production.yaml ps

curl --fail --silent --show-error \
  https://keysearcher.philpem.me.uk/health/ready

systemctl list-timers keysearcher-backup.timer
./deploy/backup.sh
./deploy/restore-test.sh

df -h /
free -h
./deploy/admin.sh campaign-list
```

Proceed only when all production containers are healthy, readiness returns
`{"status":"ok"}`, the backup timer is active, the fresh backup and isolated
restore succeed, and the host has adequate disk and memory headroom. See
[Deploy keysearcher-dash on DigitalOcean](deployment-digitalocean.md) for the
complete host and recovery procedure.

### Register trusted executors

Run each project-controlled client once with `--register-only`, then inspect the
registered executors:

```sh
./deploy/admin.sh executor-list --all --all-campaigns
./deploy/admin.sh diagnostic-result-list --executor EXECUTOR_UUID
```

Add `--register-only` to the client's normal launch command, including its
usual state directory and device options. See the client's
[worker instructions](https://github.com/philpem/keysearcher#run-a-worker) for CPU,
CUDA and FPGA examples.

Mark only executors on controlled CPU, CUDA and FPGA hosts as trusted:

```sh
./deploy/admin.sh executor-trust GPU_EXECUTOR_UUID
./deploy/admin.sh executor-trust FPGA_EXECUTOR_UUID
./deploy/admin.sh executor-trust CPU_EXECUTOR_UUID
```

When every backend registered to a controlled node should be authoritative,
review the node and apply the decision to its current executors together:

```sh
./deploy/admin.sh node-list --all-campaigns
./deploy/admin.sh executor-list EXECUTOR_UUID
./deploy/admin.sh node-trust NODE_UUID
```

The command does not automatically trust executors registered later. Review and
trust those executors separately.

A trusted executor's complete result is authoritative for coverage. Never grant
trust to a volunteer executor merely because it reports an official version or
passes the known-answer diagnostics.

### Create the draft

This runbook records `a0860c284e94b9b6` as the planned CMD05 recovery target.
Do not treat the runbook as independent evidence for that value. The complete
canonical fibre interval is `[0, 34158804736)`, representing exactly
`72057594037927936` (`2^56`) candidate keys.

Create a seeded, permuted traversal. The server reconstructs each traversal
range on demand, so this does not materialise the complete schedule in memory or
the database. Fast worker allocations within each range use the requested
15-minute duration. In recovery campaigns, slower executors receive at least
two billion candidates where that remains within the four-hour adaptive cap,
reducing durable records without allowing an abandoned assignment to grow
without bound. Test campaigns always retain their configured duration.

```sh
./deploy/admin.sh campaign-create \
  --slug cmd05-recovery-v2 \
  --name CMD05-recovery \
  --kind recovery \
  --target a0860c284e94b9b6 \
  --first-group 0 \
  --end-group 34158804736 \
  --work-seconds 900 \
  --traversal-order permuted \
  --shard-candidates 100000000000
```

The command must report exactly `72057594037927936 candidates`. Inspect the
draft before activation:

```sh
./deploy/admin.sh campaign-status cmd05-recovery-v2
./deploy/admin.sh administrative-event-list
```

Confirm all of the following values:

- `kind`: `recovery`
- `state`: `draft`
- `target`: `a0860c284e94b9b6`
- `first_group`: `0`
- `end_group`: `34158804736`
- `traversal_order`: `permuted`
- `schedule_version`: `2`
- `shard_candidate_target`: `100000000000`
- `allocated_candidates`: `0`
- `validated_candidates`: `0`

Independently compare the target bytes with the original recovery evidence
before activation. If any draft value is wrong, cancel that draft and create a
corrected campaign with a new unique slug. Draft fields cannot be edited or a
cancelled slug reused through the administration commands.

### Why the recovery campaign uses permuted traversal

Schedule version 2 divides the canonical fibre interval into approximately
candidate-sized, contiguous ranges and reconstructs any range directly from its
index. A seeded Feistel permutation maps allocation order to those canonical
ranges without repetition. Activation stores only the seed, algorithm version
and schedule hash; it does not create one database row per range.

A uniformly random key has the same expected discovery time under sequential or
permuted traversal. Permutation is nevertheless the safer operational policy:
early coverage is spread across the keyspace rather than depending on one end,
and it avoids giving an unknown selection bias a privileged location. The seed
and schedule hash make the exact order reproducible for audit and recovery.

### Activate and monitor

Activation begins allocation and makes the traversal policy immutable:

```sh
./deploy/admin.sh campaign-activate cmd05-recovery-v2
```

Start the controlled workers and monitor campaign, diagnostic and validation
state:

```sh
./deploy/admin.sh campaign-status cmd05-recovery-v2
./deploy/admin.sh executor-list --all
./deploy/admin.sh diagnostic-result-list --executor EXECUTOR_UUID
./deploy/admin.sh validation-event-list --campaign cmd05-recovery-v2
./deploy/admin.sh candidate-list --campaign cmd05-recovery-v2 --all-reports
```

Allow trusted workers to validate at least three ordinary work units before
inviting contributor nodes. Until validated work exists, new contributor
profiles correctly have no canonical work with which to qualify.

## Traversal and work sizing

Supported traversal orders are `sequential`, `outside_in` and `permuted`.
Permuted traversal generates a cryptographically random seed at activation
unless `--traversal-seed` supplies a reproducible 32-byte hexadecimal value.
All policies compile into candidate-balanced contiguous shards; workers receive
ordinary fibre intervals and pay no per-key traversal cost. The schedule hash
commits to the ordered ranges and policy inputs.

The executor's initial benchmark sizes work towards the campaign's requested
duration. Successful completions lasting at least five seconds refine that rate
with a bounded moving average. Short diagnostic and qualification jobs do not
affect the estimate.

The server retains the reported benchmark for diagnostics but caps its effect on
work sizing, lease prediction and public rate accounting with
`KEYSEARCHER_MAX_EFFECTIVE_EXECUTOR_RATE`. Hardware above that ceiling remains
eligible and returns for another assignment sooner. Global and per-node active
executor limits prevent one installation from exhausting allocation or overflowing
the historical rate counter. The defaults and deployment overrides are documented
in `deploy/production.env.example`; startup rejects an unsafe combination.

Run `lease-expire` from periodic host maintenance to mark overdue leases
explicitly:

```sh
./deploy/admin.sh lease-expire
```

Allocation also expires overdue leases before preferring abandoned work for
reassignment. Late results remain admissible, and authoritative duplicates
increase exact coverage only once.

An original worker may recover an expired lease by heartbeating it while the
campaign and work remain active, provided neither its executor nor the work unit
has another active lease. Recovery renews the original lease duration. Once the
work has been reassigned, the stale heartbeat is rejected so an old worker cannot
compete with its replacement; candidate and completion evidence from that old
attempt remain admissible under the late-result rules above.

## Protocol retention

Successful durable mutation outcomes are retained for seven days by default,
covering normal delayed retries without making the public API an unbounded
database sink. Heartbeat outcomes are retained for 24 hours because they are
short-lived liveness updates; allocations, completions and candidate reports
keep the longer window.
Idempotency conflicts are coalesced by node and operation scope for one hour and
retained for 90 days by default. All four periods are configurable in the
production environment.

The scheduled backup runs `protocol-retention-prune` only after the encrypted
off-host snapshot and its retention pass succeed. Operators can run the same
maintenance explicitly:

```sh
./deploy/admin.sh protocol-retention-prune
```

After an idempotency outcome expires, a repeated mutation relies on the underlying
resource operation's idempotent behavior and may return `200` instead of replaying
its original `201` response. An expired heartbeat retry is evaluated against the
assignment's current state and may be rejected if that assignment is now terminal.

## Integrity policy

Before an executor configuration receives campaign work, the server sends two
small diagnostics in random order: one known-positive range and one known-empty
range. The backend must report the expected outcome, exact candidate count and,
for the positive vector, the correct key. Changing the worker version, backend
version or configuration fingerprint starts a new configuration generation and
requires both diagnostics again.

These client-supplied identifiers are useful for fault grouping but are not
authenticated. A malicious client can recognise or fabricate diagnostic
results, so diagnostics never grant trust.

Contributor reputation is scoped to node, backend kind and worker version. A
new contributor profile must match three previously validated work units before
receiving primary work. Building profiles receive a 10% audit rate; established
profiles receive 5%. Qualification and audit assignments are indistinguishable
from ordinary assignments on the worker API.

Contributor disagreement freezes the affected work unit until a trusted
executor resolves it. Contributor majority cannot resolve a dispute. A mismatch
resets the responsible profile and quarantines its accepted work since its last
successful audit. Validation, reputation, quarantine, trust and revocation
changes are recorded as append-only events.

The policy reduces accidental and opportunistic false negatives; it does not
prove every negative result. A selective malicious result can escape an audit.
Public progress therefore means policy-validated coverage, not coverage
independently recomputed by project-controlled hardware.

## Pause, repair, resume or cancel

Pause stops new allocation while preserving leases and accepting late evidence:

```sh
./deploy/admin.sh campaign-pause CAMPAIGN_SLUG
```

Coverage is derived from validated work-unit records. If an operational review
finds an inconsistent aggregate, keep allocation paused and reconcile it:

```sh
./deploy/admin.sh campaign-reconcile-coverage CAMPAIGN_SLUG
```

Then either resume or cancel:

```sh
./deploy/admin.sh campaign-resume CAMPAIGN_SLUG
./deploy/admin.sh campaign-cancel CAMPAIGN_SLUG
```

Every state-changing operation is audited. Reconciliation refuses to run while
the campaign is active.

## Handle a candidate

The server verifies every reported candidate with its independent reference
implementation. A verified candidate immediately prioritises its containing
work unit for a trusted rerun while normal allocation continues. Server
verification is authoritative; the trusted rerun provides additional independent
evidence but is not required for the server to accept the candidate. Candidate
bytes remain withheld from the public dashboard.

Inspect the evidence while the campaign remains active so a trusted executor can
receive the priority rerun:

```sh
./deploy/admin.sh candidate-list \
  --campaign cmd05-recovery-v2 --all-reports
./deploy/admin.sh validation-event-list --campaign cmd05-recovery-v2
```

When server verification and the administrator's independent review are
complete, pause allocation and check the evidence again. Wait for the trusted
rerun first if it is being used as part of that review:

```sh
./deploy/admin.sh campaign-pause cmd05-recovery-v2
./deploy/admin.sh candidate-list \
  --campaign cmd05-recovery-v2 --all-reports
./deploy/admin.sh validation-event-list --campaign cmd05-recovery-v2
```

Complete the campaign with the verified report:

```sh
./deploy/admin.sh campaign-complete \
  cmd05-recovery-v2 CANDIDATE_REPORT_UUID
```

Completion does not disclose the key and does not reject late results from
already leased work. Publish a verified candidate only when disclosure is
intended:

```sh
./deploy/admin.sh candidate-disclose CANDIDATE_REPORT_UUID
```

Both candidate commands reject reports that failed server verification and are
safe to repeat with the same report. Only the first state change creates an
administrative event. More than one valid collision candidate may be disclosed.

Dashboard withholding cannot guarantee an embargo: a contributor whose worker
finds a key can observe or modify their own client and publish the candidate.

## Node and executor administration

Use these commands to inspect identity, health and provenance:

```sh
./deploy/admin.sh node-list
./deploy/admin.sh node-list --campaign CAMPAIGN_SLUG
./deploy/admin.sh node-list --all-campaigns
./deploy/admin.sh executor-list EXECUTOR_UUID
./deploy/admin.sh executor-list --all
./deploy/admin.sh executor-list --all --all-campaigns
./deploy/admin.sh diagnostic-result-list --executor EXECUTOR_UUID
```

Trust and untrust affect authoritative validation but do not erase evidence:

```sh
./deploy/admin.sh executor-trust EXECUTOR_UUID
./deploy/admin.sh executor-untrust EXECUTOR_UUID
./deploy/admin.sh node-trust NODE_UUID
./deploy/admin.sh node-untrust NODE_UUID
```

`node-list` defaults to the active campaign and omits nodes which have never
received its work. `--campaign` selects another campaign; `--all-campaigns`
includes every registered node. `executor-list` requires an exact executor UUID
or `--all`. The latter defaults to the active campaign, while adding
`--all-campaigns` includes every registered executor. Campaign-scoped executor
lists contain executors which have actually received work from that campaign.

Revoke a compromised node credential explicitly:

```sh
./deploy/admin.sh node-revoke NODE_UUID
```

Trace campaign and administrative decisions with:

```sh
./deploy/admin.sh administrative-event-list
./deploy/admin.sh validation-event-list --campaign CAMPAIGN_SLUG
```

## Public-launch gate

Before announcing the campaign to contributors:

- publish durable official client binaries and checksums rather than expiring
  CI artifacts;
- verify that CPU, CUDA and FPGA trusted executors have passed their current
  diagnostics and completed ordinary work;
- confirm the daily off-site backup and latest isolated restore;
- review disk, memory, logs and database growth after the unannounced launch;
- confirm candidate disclosure expectations, including the inability to
  enforce an embargo on a contributor who finds the key; and
- retain at least one trusted executor to resolve audits and disputes throughout
  the campaign.

An unannounced campaign may begin before the public-launch gate is complete if
the production preflight has passed and trusted capacity is online. This is not
an access-control boundary: anonymous registration remains publicly reachable,
and unsolicited nodes can request work once validated work units are available.
If that participation is unacceptable, complete the public-launch gate before
activation or add an explicit server-side admission control.
