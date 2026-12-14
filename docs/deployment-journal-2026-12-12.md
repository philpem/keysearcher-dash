# Initial DigitalOcean deployment journal

This journal records the first deployment of `keysearcher-dash`. It complements
the reusable [DigitalOcean deployment runbook](deployment-digitalocean.md) and
records observations that may reveal missing or unclear instructions. It never
records passwords, private keys, access tokens or application secrets.

## Target

| Item | Value |
|---|---|
| Date started | 12 December 2026 |
| Purpose | Early production deployment and deployment rehearsal |
| Hostname | `keysearcher.philpem.me.uk` |
| Droplet IPv4 address | `178.128.160.129` |
| Droplet plan | 1 shared vCPU, 1 GiB RAM |
| Region | London (`lon1`), as reported by the initial host name |
| SSH exposure | Public TCP 22 with key-only authentication |

Automatic GitHub deployment remained disabled during bootstrap. The repository
had no GitHub deployment environment, deployment variables or host secrets; its
only Actions secret was the read-only client-submodule deployment key.

## Preflight checks

The following checks were completed before the first SSH login:

1. `keysearcher.philpem.me.uk` resolved to `178.128.160.129`.
2. The Droplet offered the Ed25519 SSH host-key fingerprint
   `SHA256:Y8L/JesCvzmv35TzAvnJAx45AEKaeT+31IRshNArEhs`.
3. The same fingerprint was read independently from
   `/etc/ssh/ssh_host_ed25519_key.pub` through the DigitalOcean console and
   confirmed by the operator.
4. Initial root access used the operator's existing DigitalOcean key. A separate
   Ed25519 identity will be created for GitHub deployment and installed by the
   checked-in bootstrap script.

The first connection uses a temporary `known_hosts` file containing only the
confirmed Ed25519 key. Host-key checking must not be disabled during bootstrap.

## Deployment record

### Initial host inspection

The first strictly verified SSH connection found:

- Ubuntu 24.04.5 LTS on x86-64;
- 1 vCPU, 961 MiB usable RAM and no swap;
- a 24 GiB root filesystem with 22 GiB available;
- only SSH listening publicly;
- password and keyboard-interactive SSH already disabled;
- root public-key SSH still enabled; and
- UFW installed but inactive.

### Host bootstrap

The checked-in `deploy/bootstrap-ubuntu.sh` was copied to `/tmp` and run as
`root`, with the dedicated deployment public key supplied in
`DEPLOY_PUBLIC_KEY`. The script:

- installed Docker Engine 29.10.2 and Docker Compose 5.8.1 from Docker's signed
  Ubuntu repository;
- created `keysearcher-deploy` with membership of the `docker` and `sudo`
  groups;
- granted that account passwordless `sudo` access;
- created `/srv/keysearcher` and its owner-only backup directory;
- installed the dedicated GitHub deployment public key; and
- disabled root, password and keyboard-interactive SSH logins.

The new deployment identity successfully connected, accessed Docker, wrote to
`/srv/keysearcher` and used non-interactive `sudo`. A separate connection using
the original root identity was rejected with `Permission denied (publickey)`.

Effective SSH configuration must be inspected as the deployment user with
`sudo sshd -T`; cloud-init installs a root-readable configuration fragment, so
an unprivileged `sshd -T` prints a permission error rather than the complete
effective policy.

The operator's existing DigitalOcean public key is installed separately for
interactive administration. The dedicated Ed25519 key remains reserved for
GitHub Actions and has fingerprint
`SHA256:YzgHhKDnamVfv/Qx8I3LygC4xjeB5p9dbD/HOD3yhPo`.

The first `ssh-copy-id` attempt omitted `-f` and incorrectly reported that the
operator key was already installed because the connection itself authenticated
with the separate deployment key. Inspecting `authorized_keys` showed only the
deployment key. Repeating the command with `-f` installed the explicitly named
operator key; direct operator login and both public-key fingerprints were then
verified.

### GitHub environment

A GitHub environment named `production` was created with four environment
secrets: `DEPLOY_HOST`, `DEPLOY_USER`, `DEPLOY_PRIVATE_KEY` and
`DEPLOY_KNOWN_HOSTS`. Secret values were supplied directly to GitHub and were not
printed or added to this journal. The repository variable
`ENABLE_PRODUCTION_DEPLOYMENT` remained absent, so the workflow could not deploy
while the host was being prepared.

### Host firewall

UFW was configured with a default-deny inbound and default-allow outbound
policy. The initial rules restricted SSH to the administrator's observed IPv4
and IPv6 addresses. This would have prevented administration from other sites
and blocked GitHub-hosted Actions runners, which have no single stable source
address. The source-specific rules were therefore replaced with public TCP 22
access. TCP ports 80 and 443 and UDP port 443 are also public.

SSH remains restricted to the `keysearcher-deploy` account and its installed
public keys; root, password and keyboard-interactive authentication are
disabled. UFW logging is enabled at its low setting and the firewall starts
automatically. A new SSH connection using the operator key succeeded after each
firewall change.

The DigitalOcean Cloud Firewall is a separate control-plane setting. Its
presence and rules must be confirmed in the DigitalOcean control panel because
this deployment session has no DigitalOcean API credential.

The package-index refresh during bootstrap revealed 109 upgrades that the
original bootstrap did not install. The checked-in script was corrected to run
the initial non-interactive `dist-upgrade` and to install UFW explicitly. The
ordinary upgrade applied 104 packages but held back the kernel meta-packages;
`dist-upgrade` then installed kernel `6.8.0-155` and its dependencies. Two
reboots activated the updated system stack and kernel. The final package check
reported only a phased `tmux` update, with no required reboot.

During the upgrade, cloud-init reported that the original image had been
affected by CVE-2026-122155 and redacted an `admin_pass` field that had been
world-readable in instance metadata. No application or untrusted account had
run on this new host. After reboot, the root account was locked, sensitive
instance data was owned by root with mode `0600`, and the ordinary redacted
instance-data file remained mode `0644`.

### Small-disk logging policy

The production Compose file was updated before first deployment to limit every
container's Docker `json-file` logs to five 10 MiB files. This prevents
application, proxy, database or maintenance-container logs from growing without
bound on the 24 GiB root filesystem.

### Deployment assets and secret preflight

After commit `3814988` passed CI and published an immutable image, the same
non-secret archive layout used by GitHub Actions was installed in
`/srv/keysearcher`. No containers were started and the automatic deployment gate
remained disabled.

Before creating `.env`, `deploy.sh` was updated to require that file to be owned
by the deployment user with mode `0400` or `0600`. It also rejects known example
and placeholder values before pulling an image or changing Docker state. This
turns an incompletely edited template into an explicit preflight failure.

### Backup provider

Backblaze B2 was selected instead of DigitalOcean Spaces. The deployment uses
B2's S3-compatible API, as recommended by Restic, with a standard application
key restricted to the backup bucket. Provider-specific `SPACES_*` environment
names were replaced with `BACKUP_ACCESS_KEY_ID` and
`BACKUP_SECRET_ACCESS_KEY`; the container maps these values to the AWS-compatible
variables consumed by Restic's S3 backend.

The DigitalOcean Cloud Firewall remains disabled by operator choice. UFW is the
active host firewall and exposes only key-only SSH, HTTP and HTTPS.

### Backup repository initialization

The production `.env` was migrated to the provider-neutral backup variable
names and revalidated without printing its values. Restic authenticated to the
Backblaze B2 S3-compatible endpoint and initialized repository
`dc2bf8d496`. Listing snapshots then succeeded and correctly returned an empty
repository. No database snapshot existed yet because the application had not
been deployed.

### First production deployment

CI run `49046159899` passed its test and publish jobs for commit `91df64a`; the
production deploy job remained disabled. GHCR authentication was tested from
the Droplet, and the published image was resolved to immutable digest
`sha256:23fe651c20893a044c1c05bc89f83395706e1fe87794671389ae173155e3d1e2`.

The manual first deployment started PostgreSQL, applied all migrations through
`ae2c4800f4c1`, and started the application and Caddy. The deploy script's
internal readiness check passed and recorded that digest in `current-image`.
The public `/health/ready` endpoint returned `200` with `{"status":"ok"}` over a
valid certificate and included the configured security headers. Plain HTTP
redirected to HTTPS with status `308`. The status page returned the expected
`404` because no campaign has been created.

Only SSH, HTTP and HTTPS were publicly bound; PostgreSQL and the application
port remained private Docker-network listeners. At idle, the application used
about 130 MiB, PostgreSQL 61 MiB and Caddy 13 MiB. The host reported 396 MiB of
available memory, no swap, and 20 GiB free on its 24 GiB root filesystem. No
out-of-memory event was observed.

### TLS host-name hardening found during validation

Flask rejected a direct request with an untrusted `Host` value with status
`400`, confirming that the configured trusted-host boundary is active. Caddy
did not forward a request whose HTTP `Host` differed from the TLS Server Name
Indication value, but its default no-route response was an ambiguous empty
`200`. The checked-in Caddyfile now enables `strict_sni_host`, which returns
`421 Misdirected Request` for this mismatch. The Caddy 2.10.2 production image
successfully validated the revised configuration. The revised asset must be
deployed and the public `421` response confirmed before the rehearsal is
accepted.

Commit `f593609` passed CI and published digest
`sha256:3b292ff31cccf3488aa393daadc46cd678884bab02a7eb489eb6bca9df07dab7`.
The upgrade created and uploaded Restic snapshot `6b28ef5d`, reapplied the
already-current schema without error, and made the new application image ready.

Compose did not recreate the running proxy because changing a bind-mounted
Caddyfile does not change the container definition. A manual zero-downtime
`caddy reload` activated the configuration; the public mismatch probe then
returned `421` while readiness continued to return `200`. `deploy.sh` now
performs that reload explicitly and fails the deployment if it cannot be
applied, preventing future asset-only proxy changes from remaining dormant.

### First isolated restore test

The first restore attempt stopped before downloading data because
`/srv/keysearcher/restore` was owned by root. Docker had created the missing
bind-mount source directory when Restic was first run; the bootstrap script had
created the backup directory but omitted the restore directory. The host
directory was corrected to mode `0700` and ownership
`keysearcher-deploy:keysearcher-deploy`.

The retry downloaded snapshot `6b28ef5d`, verified and restored its compressed
dump into a disposable PostgreSQL container with networking disabled, and
reported zero rows in each of the five expected tables for the as-yet empty
database. It then removed the temporary container, volume and restored files.
The bootstrap now creates both maintenance directories, and `restore-test.sh`
reports an explicit ownership diagnostic if its workspace is not writable.

### Scheduled backup retention correction

The systemd service was installed and run manually before enabling its timer.
It completed successfully and uploaded snapshot `056761f7`, but Restic listed
that snapshot and `6b28ef5d` as separate retention groups. Each `docker compose
run` maintenance container has a different generated hostname, while Restic's
default retention grouping includes hostname and path. Left unchanged, the
policy would retain a separate group for every run and fail to bound storage.

The backup and forget commands now both use `--group-by tags`. The stable
database tag identifies this backup set while excluding both the disposable
hostname and the timestamped dump path. The daily timer remains disabled until
a post-fix backup demonstrates that the policy treats the existing snapshots as
one group.

Commit `90bc5f0` passed CI. Deployment of its image digest
`sha256:c9e33442d48fc7579359a619f2bd2c85b4dc19c35294f5c90728064d52c1bcc6`
used snapshot `056761f7` as its parent and created snapshot `61fa7b85`.
Retention considered all three snapshots as one group, removed the redundant
middle snapshot and pruned its unused repository data. It retained the oldest
restore-tested snapshot and the newest snapshot. The deployment also exercised
the new automatic Caddy reload and passed application readiness.

The daily systemd timer was then enabled. Its first scheduled activation is
03:15 UTC with up to 30 minutes of randomized delay; `Persistent=true` catches
up after downtime. Final checks found all three production containers healthy,
376 MiB of host memory available, no disposable restore resources, public
readiness `200`, and TLS/Host mismatch rejection `421`. `current-image` records
the `c9e334...bcc6` digest and `previous-image` retains the prior healthy digest
for application rollback.

After the manual deployment, backup and restore gates passed, the GitHub
repository variable `ENABLE_PRODUCTION_DEPLOYMENT` was set to `true`. The push
containing this journal update is the first end-to-end validation of the
GitHub-hosted production deployment job.

GitHub Actions run `49048160354` completed successfully. Its test and publish
jobs passed, and the production job authenticated with the dedicated deployment
key, uploaded only the checked-in deployment archive, and completed in 51
seconds. Production recorded immutable digest
`sha256:e6de6f642de62945017c76f38778cf9ce42eab72a8512d8ed07bfe42eb293ed9`.
An independent post-deployment check returned readiness `200`, TLS/Host
mismatch rejection `421`, and an active backup timer. Automatic deployment from
`master` is therefore enabled and proven.

## Campaign A production rehearsal

The bounded `staging-a` test campaign was created and activated through the
production administrator CLI. Its range covers 256 fibres beginning at group
`5090331686`, and its known target is `d79f844a0369d048`. Two independent CPU
worker identities were registered through the public API and then explicitly
trusted through the CLI. Both workers completed one concurrently allocated work
unit. Peak active workers reached two, the second worker reported candidate
`23242526272829`, and the server independently marked report
`3acc5e12-df91-47a9-b699-a13a2bb0435c` as verified and withheld. The public
dashboard showed no candidate bytes and redacted both contributing node IDs.

The validation event log recorded both work units as `trusted_accepted`, but
the campaign aggregate recorded only 456,533 of 913,066 validated candidates.
The campaign was immediately paused; at that point the candidate remained
withheld and the campaign had not been administratively completed. A local
PostgreSQL regression
reproduced the defect: the completion request eagerly loaded the campaign before
taking its row lock, then reused that stale SQLAlchemy identity-map object after
waiting for the other transaction. The repair force-refreshes locked campaign
and work-unit rows before changing coverage. It also adds an audited
`campaign-reconcile-coverage` command that derives the aggregate from validated
work-unit records and refuses to operate while a campaign is active.

Commit `4d5d949` passed GitHub Actions run `49053108288`, including migration
drift checks and the concurrent PostgreSQL regression. The workflow published
and automatically deployed immutable image digest
`sha256:a60f0f00b7ca45958165f65d31878cc272c2704eef2815b84bd7c5970a8db609`.
Production readiness remained healthy after migration `b72b53d215f4` was
applied. The audited reconciliation then corrected validated coverage from
456,533 to 913,066, matching both validated work units and allocated coverage.

The verified candidate report was used to complete the campaign. The public
dashboard continued to show `yes (withheld)` after completion, proving that
campaign completion does not bypass the release decision. A separate
`candidate-disclose` operation then released the known test key. Final checks
showed campaign state `completed`, candidate `23242526272829`, zero active
workers, a historical peak of two, two redacted contributors, exact coverage,
and append-only events for reconciliation, completion and disclosure. Campaign
A therefore passed the production deployment and release-gate rehearsal.

## Executor diagnostics and Campaign B rehearsal

Commit `62a6061` added server-issued positive and negative backend diagnostics,
immutable per-configuration diagnostic evidence, an operator inspection command,
and client revision `071eeaa` through the pinned submodule. GitHub Actions run
`49057780909` passed lint, formatting, dependency audit, migration, migration-
drift, test and container-build gates. It published and automatically deployed
immutable image
`sha256:8f7d46c26ca9db075138b0a6a31ad5d9214e791bd27c24980b37116fc9896821`.
The deployment applied migration `d2c78bd31e64`; public readiness subsequently
returned `200`.

Before interactive administration, the Droplet's live Ed25519 host key was
fetched into an ignored scratch file and its fingerprint was recomputed as
`SHA256:Y8L/JesCvzmv35TzAvnJAx45AEKaeT+31IRshNArEhs`, exactly matching the key
confirmed during bootstrap. All SSH commands retained strict host-key checking.

The bounded `staging-b` test campaign was created with campaign UUID
`bdb12275-fc96-45ca-8d21-d3d7a6eb1f7e`, target `d79f844a0369d048`, sequential
groups `5090331686` through `5090331689` inclusive, and one-second requested
work units. The first creation command used a display name containing spaces;
SSH's remote command parsing removed the intended grouping and Flask rejected
the command before changing state. The successful retry used the shell-safe
display name `Campaign-B-diagnostic-gate-rehearsal`. The campaign was then
activated through `admin.sh`.

Trusted executor `f260d7df-7e07-4357-b111-7c4d5d294e4a` reused its durable
Campaign A identity. Registering client version `0.2.0` advanced its
configuration generation from zero to one and cleared its old benchmark. It
reported a new measured rate of 137,205 candidates per second, passed
`known-positive-v1` with exact candidate `23242526272829`, passed
`known-negative-v1` with `not_found`, and only then received campaign work. Its
first 456,533-candidate work unit found the known key; the server independently
verified candidate report `3658f499-bffe-41b0-8ebc-d386b53e04b1` and accepted
the trusted completion as authoritative coverage.

The remote fault simulator was invoked with the exact active campaign UUID. Its
new untrusted executor first passed the randomly issued negative diagnostic,
then falsely reported `not_found` for the positive diagnostic. The server stored
that result as failed and did not issue campaign work. Before disclosure, the
dashboard showed the real contributor and `yes (withheld)` but did not contain
the diagnostic-only node UUID or candidate bytes.

The verified report was used in separate `campaign-complete` and
`candidate-disclose` administrator operations. Final state was `completed`,
with 456,533 validated of 1,826,132 bounded candidates: the expected 25% because
the known key was found in the first work unit and the administrator then ended
the test. The dashboard showed the disclosed test key, zero active workers, a
peak of one, and one redacted contributor. `diagnostic-result-list` retained the
trusted positive and negative passes plus the simulator's negative pass and
positive failure. Public readiness remained healthy.

## Seven-tile FPGA and baseline x86 qualification

Client pull request `philpem/keysearcher#4` added runtime-selected AVX2 and
baseline SSE2 CPU bitslicing, multithreaded recovery within one FPGA-reported
fibre, and an aggregate CPU admission benchmark. The default 50,000-candidate-
per-second floor controls only ordinary CPU execution; a rejected CPU remains
available to verify FPGA matches. The release software bill of materials now
derives its version from the CMake project version instead of a separate
packaging literal. All Linux, Windows, sanitizer and pinned core-ELF checks
passed before merge commit `8e5d3c7`.

The physical board on `thinclient` was programmed with
`cmd05_fibre_ctrl448_protocol_v2_00020002.bit`, whose SHA-256 is
`3ba067413ce89d43de0c798ea30bc5ec6bf6ba916f15a20fb15823e7a6862dbe`.
Capability discovery reported build `0x00020002`, seven tiles, 448 lanes,
100 MHz and 200 MHz clocks, and feature mask `0x0000001f`. Direct full and
partial-batch tests measured approximately 5.25 million candidates per second;
the production worker benchmark measured 4.93 million candidates per second.

The two-core AMD G-T56N host measured approximately 10,400 candidates per
second in aggregate, so it is correctly omitted as an ordinary CPU executor at
the default floor. SSE2 bitslicing and two-thread ordinal partitioning recovered
the known key from a 456,533-candidate fibre in approximately 48 seconds. The
previous scalar recovery path had not completed after 17 minutes and was
stopped. The host CPU remains responsible for exact recovery and portable
reference verification when the FPGA reports a matching fibre.

The first production positive diagnostic for executor
`596a1387-25f0-43ab-a70f-5ecff69ad596` returned `not_found` and was retained as
failed immutable evidence. The same release binary subsequently passed the
exact vector through a standalone C++ backend probe, followed by 25 successful
repetitions. A fresh production executor
`b2e477b7-b83e-4610-8a30-a8841e66e871` then passed both
`known-negative-v2` and `known-positive-v2`; the positive result recovered key
`00000000000000`. A system-call trace confirmed that the successful request
contained target bytes `eef6b057f92c7692`, active mask `0x01` and the canonical
group-zero descriptor. The earlier false negative was not reproducible and is
not attributed to a confirmed software or protocol defect. Retaining both
results demonstrates the intended diagnostic behaviour: a failed executor
generation remains blocked, while a separately registered executor must pass
its own diagnostics before it can proceed.

Client master CI run `49131276106` passed Linux, Windows, sanitizer and pinned
release-package jobs for merge commit `8e5d3c7`. The published
`keysearcher-linux-x86_64` checksum is
`71b06e284857f1cdd5dda4295709f2774a76cb1a16c2de49481012e76a9f155d`.
Its software bill of materials reports version `0.8.0`, and its dynamic
dependencies are limited to glibc and the x86-64 ELF interpreter. Dashboard
master CI run `49131879831` passed its test, publish and deployment jobs for
commit `2cb1a7f`. Production recorded immutable image digest
`sha256:ef562ff11eb7d4b01c8fb98f6b126563d435016f7e9624e8baa6e1b162882ded`;
all three containers were healthy and public readiness returned `200` with
`{"status":"ok"}` after deployment.

## Campaign C physical FPGA rehearsal

The bounded `staging-c-fpga` test campaign was created with campaign UUID
`a0a1e752-beef-439a-b690-dc0026d262e5`, target `d79f844a0369d048` and the
single canonical fibre `[5090331686, 5090331687)`. Qualified executor
`b2e477b7-b83e-4610-8a30-a8841e66e871` was explicitly trusted as the
project-controlled FPGA before campaign activation. Its production benchmark
measured 4,987,050 candidates per second.

The FPGA completed the 456,533-candidate work unit, after which the host SSE2
recovery found and reported candidate `23242526272829`. The server independently
verified candidate report `c566bc47-c52a-41e9-8571-ee35f944b396` and recorded
the completion as `trusted_accepted`. Campaign coverage reached exactly 456,533
allocated and validated candidates, with a peak of one active worker.

Separate administrator operations completed the campaign with that report and
then disclosed the known test key. The public dashboard showed the campaign as
completed, displayed `23242526272829`, and identified its only contributor as
the redacted node `3f6aa798…0860`. Campaign C therefore passed the complete
physical FPGA path: allocation, accelerated fibre search, independent host
recovery, candidate submission, authoritative validation, campaign completion
and controlled disclosure.

## Local NVIDIA CUDA qualification

The core ELF published by client master CI run `49143555856` was qualified on
an NVIDIA GeForce RTX 4060 with driver 580.196.07. Its SHA-256 was
`12e43986182f406ea63c30e3b0d49c14b236adfe9b22189d0f48f50ae18890c0`.
Device discovery reported the CPU and stable CUDA device without loader
environment overrides. The CUDA backend contract test passed on the physical
GPU. Standalone comparisons then tested 10,000 candidates through the full and
fibre paths and 10,000 through the scalar and word-bitsliced fibre paths, with
zero mismatches in both cases.

A dedicated disposable PostgreSQL database hosted a single-fibre test campaign
for target `d79f844a0369d048` and canonical range
`[5090331686, 5090331687)`. The existing real-worker integration harness used
the published ELF with only its CUDA backend enabled. It passed randomly ordered
`known-negative-v2` and `known-positive-v2` diagnostics; the latter reported the
exact key `00000000000000`. The executor fingerprint was
`cuda-word-bitsliced-v1.8.9`, and its benchmark measured 35,730,092 candidates
per second.

The CUDA worker searched all 456,533 candidates, recovered
`23242526272829`, and submitted it through the normal HTTP API. The server
independently verified the candidate and accepted the trusted completion, giving
exact allocated and validated coverage. The same harness submitted a deliberate
false negative for the positive diagnostic from an untrusted API simulator; the
server retained it as failed evidence and issued no campaign work to that
executor. Separate administrator commands completed the campaign and disclosed
the verified test key. The complete harness passed in 4.31 seconds.

## AMD and Intel backend-kind production migration

Dashboard merge commit `8e64540` extended the worker API and persisted
executor/assignment constraints to accept the optional `hip` and `sycl` GPU
backend kinds. Migration `73fbc8a52b19` retains `cpu`, `cuda` and `fpga`, and
its downgrade refuses to discard rows that use either newly admitted kind.

Production workflow run `49152420373` passed lint, formatting, dependency
audit, migration drift, 55 PostgreSQL-backed tests, container construction and
immutable publication. It deployed
`ghcr.io/philpem/keysearcher-dash@sha256:b43e7ac513371d9c61369e5ba5600bbca5c0a271347c9e9f924cfa9067738e82`.
The remote deploy applied `f806a073c3dd -> 73fbc8a52b19`, reported the database
and application containers healthy, and completed its readiness check. A
separate public request to `https://keysearcher.philpem.me.uk/health/ready`
returned `200` with `{"status":"ok"}` after the workflow completed.

## Backend provenance and selective rework deployment

Dashboard merge commit `74af08c` added immutable backend-provenance snapshots
to assignments and administrator commands for inspecting and selectively
reworking suspect results. Production workflow run `49182002545` passed its
test, migration, container publication and deployment jobs. It published and
deployed
`ghcr.io/philpem/keysearcher-dash@sha256:c8f4a0ca8b70649238701dd55ac20299ba0e5b78a84fdc3fe8871c0b96b68431`.

Before migration the deployment created Backblaze B2 snapshot `4daaebae`. It
then applied migration `73fbc8a52b19 -> 4ab9c5de1287`, recreated the
application container and waited for the database and application health
checks. The workflow reported the application ready. A separate public request
to `https://keysearcher.philpem.me.uk/health/ready` returned `200` with
`{"status":"ok"}` after deployment.

## Correction to the CUDA qualification description

The earlier “Local NVIDIA CUDA qualification” entry records valid smoke and
integration evidence, but its use of the unqualified word “qualification” was
too broad. The direct contract check searched one candidate, the staging
campaign searched 456,533 candidates, and the standalone regression was
bounded to at most 4,194,304 candidates. None crossed the CUDA engine's
4,194,304-candidate launch boundary within one fibre; the largest canonical
fibre contains 16,777,216 candidates.

A later randomized startup test selected an 11.6-million-candidate fibre and
therefore exercised progress reporting between launches. It found that the
engine reported zero complete fibres after an intermediate launch, violating
the worker callback's strictly increasing completed-fibre contract. The client
fix suppresses intermediate reports until another whole fibre has completed,
and a 16,777,216-candidate CUDA regression now covers the boundary.

Accordingly, the earlier evidence should be read as
`hardware-conformance-tested` only for the scenarios it exercised, not as
`release-qualified`. Release qualification remains pending for the exact
packaged client artifact and will require the expanded boundary matrix and
artifact-bound qualification report. The server's first-three-work-unit
cross-validation remains a containment measure, not a substitute for that
client release gate.

## Private-preview deployment recovery

Dashboard merge `2fdff8c` deployed application image
`ghcr.io/philpem/keysearcher-dash@sha256:fea61e21d106d98408ea805b3f4ebc6816409afa4aad026cfe39858f5db0f420`.
The application rejected the existing human-entered test-preview password at
startup because the new configuration validation incorrectly required exactly
64 characters. Both Gunicorn workers exited and the public readiness endpoint
returned `502`.

The documented rollback command created Backblaze B2 snapshot `7482ae4d`, but
then stopped before replacing the application. Its post-backup retention step
invoked `admin.sh --help` in the crash-looping application container. The
previous immutable image
`ghcr.io/philpem/keysearcher-dash@sha256:6ca6166c5ca5db8727fe01701c21d19115f91a45464bcecbfcbc428795249a8a`
was therefore started directly with the production Compose file. Image
bookkeeping was updated only after its internal readiness check succeeded. The
rollback limitation is tracked as GitHub issue 41.

Pull request 40 removed the inappropriate machine-token length rule while
retaining the deployed environment name, added per-source password-attempt
throttling, and documented the value as a password. Master workflow
`49329933172` passed tests, published the corrected immutable image and deployed
`ghcr.io/philpem/keysearcher-dash@sha256:25e5c858a2f7e0fc749b78cd735abef996d16607e6ed8da768f1e284f0800a85`.
All three production containers were healthy afterwards, public readiness
returned `200` with `{"status":"ok"}`, and `campaign-list` showed only the
completed `staging-a`, `staging-b` and `staging-c-fpga` campaigns.

## Protocol-v3 physical-backend preflight

Client master commit `d349b5e57f7ae92bc03dc84b5ce290225fcf8530`
combined safe automatic defaults, generation-zero diagnostic handling,
two-stage graceful shutdown and the production protocol-v3 FPGA qualification
policy. Master CI run `49334548428` passed the Ubuntu, Windows, sanitizer and
core-release jobs. The downloaded core artifact's ELF SHA-256 was
`609158f64f17063afda4455b0375f6f3c96b697ec32aa4b6571d23027bfa6025`;
all packaged checksums, including both retained FPGA images, passed. The ELF's
only dynamic dependency was glibc.

The exact packaged ELF passed its local self-test on coyote. The default CPU
executor selected five AVX2 bitsliced threads. The NVIDIA GeForce RTX 4060
reported fingerprint `cuda-word-bitsliced-v1.8.9` and passed its smoke,
16,777,216-candidate random-positive and random-negative tests. The same ELF
was copied to thinclient and verified against the artifact checksum before use.
Its FPGA self-test identified build `0002000B`, five tiles, 400 lanes,
100/150 MHz clocks and feature mask `0x0000007f`; positive and negative tests
passed. The board also returned its known physically invalid System Monitor
values, which remained advisory and did not affect admission.

Fresh state directories registered generation-zero CPU, CUDA and FPGA
executors. Only those three project-controlled executors were marked trusted.
The private `preflight-d-v3` test campaign used target `d79f844a0369d048`,
sequential canonical interval `[5090331686, 5090331942)`, one-second work
targets and 117,097,750 candidates. Draft inspection confirmed zero allocation,
zero validation and no schedule hash before activation.

Thinclient started first. Its FPGA benchmark measured 6,481,923 candidates/s,
both server-issued diagnostics passed, and its first work unit recovered
`23242526272829`. The server independently verified candidate report
`c58fdddc-945a-4e11-bd3c-024e7e0dbd0b` and kept it withheld. Coyote then ran
the CPU and CUDA executors concurrently. CPU measured 520,249 candidates/s;
CUDA measured 36,647,809 candidates/s. Both executors passed positive and
negative server diagnostics, with CUDA receiving them in negative-then-positive
order.

All 18 work units were accepted authoritatively with no conflicting profile:
FPGA completed 70,389,088 candidates across 11 work units, CPU completed
2,294,523 across five, and CUDA completed 44,414,139 across two. Campaign
allocation and validated coverage both reached exactly 117,097,750. Peak active
workers was three and peak aggregate search rate was 43,649,981 candidates/s.

After both clients reported that no work remained, one Ctrl-C was sent to each.
Both printed that shutdown was requested, confirmed that current work would be
finished, printed `Shutdown complete.`, and exited successfully. The campaign
was then administratively completed with the verified report. It remains
private and the known test key remains withheld. The ordinary public dashboard
contained neither the campaign slug nor candidate bytes, while `/?test=true`
returned the restricted-preview password form.

## Rollback and restore-test repairs

Pull request 43 changed rollback so it does not depend on the currently deployed
application being able to start. The rollback path still serialises deployment,
pulls the selected immutable image, waits for PostgreSQL, creates a local dump
and checksum, uploads an encrypted Backblaze B2 snapshot, starts the selected
image, verifies readiness and only then updates image bookkeeping. Application-
dependent protocol-retention maintenance and old-image migrations are skipped
only during rollback. Master merge `c5226b0` deployed successfully and closed
issue 41.

A fresh backup produced B2 snapshot `3bb6ecfc`, but its restore test exposed a
separate race: `pg_isready` could succeed before the requested
`keysearcher_restore` database existed. Pull request 44 changed the gate to run
`SELECT 1` against that exact database. Master merge `8d31bbc` deployed
successfully. A subsequent snapshot, `7152d177`, restored successfully with
four campaigns, 12 nodes, 22 work units, four candidate reports and 22
validation events. At that point the 24 GiB root filesystem had 11 GiB free;
the 1 GiB Droplet had 340 MiB available and no swap.

## Client beta.5 artifact qualification checkpoint

Client revision `d349b5e57f7ae92bc03dc84b5ce290225fcf8530` was tagged and
published as prerelease `v0.8.0-beta.5`. Workflow `49342129982` built both the
CPU/FPGA/NVIDIA core archive and the AMD/Intel beta AppImage. The attached core
archive exactly matched the independently tested archive and had SHA-256
`7f14af366f6ee248968f7d36cbcb22a3cfdb9e7dd3c2d3e4cc245553eff2788f`.

Artifact-bound CPU, CUDA and FPGA reports were attached to the release. CPU
covered SSE2 and AVX2 with one and four threads; CUDA ran for 600 seconds on the
RTX 4060; FPGA ran for 604 seconds against protocol-v3 build `0002000B`. The
prerelease was deliberately not promoted: durable HTTP outage recovery is a
client release blocker, and rebuilding the archive changes the digest to which
these reports are bound.

## Lazy permuted production traversal

Pull request 45 replaced eager traversal materialisation with schedule version
2. The server derives a fixed number of contiguous canonical ranges directly
from their indices and uses a seeded, bijective Feistel permutation to select
their allocation order. Workers still search ordinary contiguous ranges. The
complete recovery interval produces 720,576 traversal ranges at the configured
100-billion-candidate target without creating any `campaign_shard` rows.
Already-active version-1 campaigns retain their stored-row allocation path;
obsolete version-1 drafts are rejected at activation.

Local verification passed 137 PostgreSQL-backed tests with two intentional
skips and one staging rehearsal deselected. Pull-request CI and master workflow
`49349916680` passed lint, formatting, dependency audit, migration drift, tests,
container construction, immutable publication and automatic deployment. The
deployed image is
`ghcr.io/philpem/keysearcher-dash@sha256:ebcd6165c3eecf98a167dd9c334e6000783930d1caf956dfc406b108977f2fb8`.
An independent public readiness request returned `200` with
`{"status":"ok"}`.

The inactive sequential draft `cmd05-recovery`
(`e7f3ce75-fe03-4b5d-a48c-075688ea73ab`) was cancelled. It had allocated and
validated zero candidates. A private inactive replacement,
`cmd05-recovery-v2` (`d0f29f6c-056a-4ef1-b5f9-b7bc12465f27`), was created with
target `a0860c284e94b9b6`, canonical interval `[0, 34158804736)`, exactly
`72057594037927936` candidates, 900-second work targets, permuted traversal,
schedule version 2 and a 100-billion-candidate traversal-range target. It
remains a draft with no seed or schedule hash and zero allocation. The four
completed private test campaigns were retained as audit evidence rather than
deleted. Do not activate the recovery draft until the target bytes are checked
against independent original evidence and the client outage-recovery release
gate is resolved.

## Client beta.6 release and final preflight

Client pull request 47 added durable control-plane outage recovery without
changing the CPU, CUDA or FPGA search algorithms. Pull request 39 updated the
GitHub Actions dependencies used by the client build. Client revision
`4213ead4ac746f38b6ca315e5b2686b3d6605a1a` was tagged as
`v0.8.0-beta.6`. Release workflow `49379491804` built the CPU, FPGA and NVIDIA
core archive and the compile-tested AMD and Intel MultiGPU AppImage. The
attached core archive matched the staged workflow artifact byte for byte and
had SHA-256
`ea7dfe9ec56f685a5e9f7cd056d683e3fae463654a41f147f8e71cf2be059f31`.

The exact attached archive passed artifact-bound qualification on all core
backends. CPU qualification exercised SSE2 and AVX2 with one and four threads
for 946.303 seconds. CUDA completed 711 iterations in 600.001 seconds on the
RTX 4060. FPGA protocol-v3 build `0002000B` completed 45 iterations in 604.607
seconds. Every configuration repeatedly recovered a planted candidate from a
complete 16,777,216-candidate fibre and returned no candidate for the negative
test. The reports contained no host, user, node, device-path or physical-device
identifiers. Promotion workflow `49385109012` validated the archive binding and
complete release policy, attached the aggregate attestation and promoted the
release.

Dashboard pull request 47 added a public API regression for a candidate
submitted by the original worker after its lease had expired and the work had
been reassigned. The test verifies that the late candidate remains accepted and
server-verified, both matching reports remain traceable, and validated coverage
is counted once. The full PostgreSQL-backed suite passed with 137 tests, two
intentional skips and one staging rehearsal deselected. The merged image
`ghcr.io/philpem/keysearcher-dash@sha256:bd34b158baf9c62d17623c5ab28f901bb5848337ffd96efef63b7f9cdd1cf6e7`
deployed automatically, and the public readiness endpoint returned HTTP 200.

The production launch checks found healthy application and database containers
and an active backup timer. Backblaze B2 snapshot `0743ac03` restored
successfully into the isolated restore database, which contained six campaigns,
12 nodes, 22 work units, four candidate reports and 22 validation events. The
24 GiB root filesystem had 11 GiB available. The 1 GiB Droplet had 346 MiB
available and no swap.

The private `preflight-e-beta6` campaign used target `d79f844a0369d048`,
canonical interval `[5090331686, 5090331942)`, one-second work targets and
117,097,750 candidates. Draft inspection confirmed zero allocation, zero
validation and no schedule hash before activation. Fresh client state created
new generation-zero CPU, CUDA and FPGA executors. Each executor passed the
server's positive and negative diagnostics before receiving campaign work. The
three project-controlled executors were then marked trusted.

The exact promoted client recovered known candidate `23242526272829`, which the
server independently verified and withheld as candidate report
`5920d853-9862-46d7-badb-8bfb109f8702`. CPU completed 2,739,198 candidates
across six work units, CUDA completed 107,967,090 across three, and FPGA
completed 6,391,462 in one. All ten results were accepted authoritatively with
no conflicting profile. Allocated and validated coverage both reached exactly
117,097,750, with three active executors and a peak aggregate rate of
44,000,816 candidates/s.

One Ctrl-C was sent to each running client after the server reported that no
work remained. Both clients acknowledged the drain request, printed
`Shutdown complete.` and exited successfully. The campaign was completed with
the verified report and remains private. The recovery campaign remains an
untouched draft with zero allocation and no schedule seed or hash. Independent
confirmation of its target value is the only remaining activation gate.

## Production recovery launch

The target gate was resolved against the SEC firmware disassembly rather than a
derived runbook or client constant. The Ghidra export contains ROM bytes
`A0 86 0C 28 4E 94 B9 B6` at `$EB19-$EB20`. At `$ECA6-$ECB1`,
`handle_cmd05` iterates Y from seven to zero, XORs each crypto result byte with
`$EB19,Y`, accumulates every difference and accepts only an all-zero result.
Mechanically concatenating those eight ROM bytes produced
`a0860c284e94b9b6`, exactly matching the inactive production draft. The
annotated `firmware/firmware-sec.s` records the same bytes as
`cmd05_crypto_expected`.

The promoted beta.6 ELF, SHA-256
`66f1d3601ded3507e9dd05163eb323ecc8f23e6127e6d4048172ba72e8b73bfb`,
was installed on cheetah and thinclient. Each host uses a fresh owner-only
state directory at `~/.local/state/keysearcher/production` and an enabled user
service. Cheetah automatically selected five idle-priority AVX2 CPU threads and
the RTX 4060 CUDA provider. Thinclient uses only FPGA protocol-v3 build
`0002000B` through the stable UART path
`/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0`.

The fresh production executors passed both server-issued generation-zero
diagnostics before they were trusted. CPU benchmarked at 408,295 candidates/s,
CUDA at 37,101,463 candidates/s and FPGA at 6,482,581 candidates/s. The
project-controlled executor IDs are:

- CPU: `db78b69e-8c35-4f5f-98f3-5ddd697ef0f7`
- CUDA: `8ee45327-29c2-46a0-9c13-05b1bb81e242`
- FPGA: `1c5bbfe9-e2c9-436d-b11b-bd6694fea34e`

Campaign `cmd05-recovery-v2` was then activated from its zero-allocation draft.
The seeded permuted schedule has hash
`0cb7ea859abf0aa19aef376ab6a93f653eb73caef0f72ce4eb5bc8910c51e81a`.
Its first three assignments contained 39,589,221,408 candidates, sized to
approximately 15 minutes for each backend. The campaign was published so that
the public dashboard shows validated progress, current rate and active-worker
counts. The target remains absent from public HTML, and candidate disclosure
remains an explicit administrator action.

All three first assignments returned accepted `not_found` results without a
conflicting profile. CPU validated 366,944,116 candidates, FPGA validated
5,832,099,328 and CUDA validated 33,390,177,964. The total validated coverage
after the first batch was exactly 39,589,221,408 candidates. The second batch
was allocated immediately, all three workers remained active with zero service
restarts, peak aggregate rate reached 44,049,936 candidates/s and no candidate
had been reported.

Cheetah has user lingering enabled, so its service starts without an interactive
login. Thinclient's user service is enabled and currently running, but lingering
is not enabled. An administrator must run `sudo loginctl enable-linger philpem`
on thinclient to make the user service start before login after a reboot. The
FPGA also loses its SRAM configuration on power loss; the documented privileged
programming service still needs to be installed if unattended reboot recovery
is required.
