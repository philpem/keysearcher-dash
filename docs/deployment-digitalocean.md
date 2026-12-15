# Deploy keysearcher-dash on DigitalOcean

This runbook deploys the control plane to one Ubuntu 24.04 Droplet. It is written
for a release engineer familiar with SSH, DNS and the DigitalOcean control panel;
no knowledge of the application internals is assumed.

Do not use this procedure for the recovery campaign until the staging rehearsal
at the end has passed, including an encrypted off-host backup and isolated
restore. A backup that has not passed `restore-test.sh` is not accepted evidence
of recoverability.

## Values worksheet

Record these values in the team's secret record before starting:

| Name | Purpose |
|---|---|
| `KEYSEARCHER_DOMAIN` | Public DNS name, for example `search.example.org` |
| `KEYSEARCHER_METRICS_BEARER_TOKEN` | Optional dedicated random token for Prometheus scrapes |
| `DROPLET_IPV4` | Static public address assigned by DigitalOcean |
| `OPERATOR_PUBLIC_KEY_FILE` | Existing human administrator SSH public-key file |
| `DEPLOY_PUBLIC_KEY` | Dedicated Ed25519 public key used by GitHub Actions |
| `DEPLOY_PRIVATE_KEY` | Matching private key, stored only in GitHub |
| `CADDY_EMAIL` | Certificate-expiry contact address |
| `GHCR_USER` / `GHCR_TOKEN` | Read-only package credential for the Droplet |
| `RESTIC_REPOSITORY` | S3-compatible URL ending in the dedicated backup prefix |
| `RESTIC_PASSWORD` | Independent encryption secret held in the secret record |
| `BACKUP_ACCESS_KEY_ID` | Access-key ID restricted to the backup bucket |
| `BACKUP_SECRET_ACCESS_KEY` | Matching restricted secret key |

Generate a dedicated deployment key with `ssh-keygen -t ed25519 -f
keysearcher-deploy`. Do not reuse a personal SSH key.

## 1. Create the Droplet and firewall

In the DigitalOcean control panel:

1. Create an Ubuntu 24.04 LTS Basic Droplet with 1 GiB RAM and 25 GiB disk for
   the expected low-volume service. Select the required region, enable
   monitoring, IPv6 and Droplet backups, and add the tag
   `keysearcher-production`. Treat 1 GiB as provisional until the campaign,
   backup and isolated-restore rehearsal has passed; resize to 2 GiB if the host
   swaps heavily or approaches an out-of-memory condition.
2. Create a Cloud Firewall for that tag. Allow TCP 22, TCP 80 and TCP/UDP 443
   from all IPv4 and IPv6 sources. Leave outbound traffic allowed. GitHub-hosted
   Actions runners need public TCP 22 access and do not have one stable source
   address; the host restricts SSH to named users and installed public keys.
3. Create an `A` record from `KEYSEARCHER_DOMAIN` to `DROPLET_IPV4` and, if IPv6
   is in use, the corresponding `AAAA` record. Confirm both resolve before the
   first deployment.

DigitalOcean recommends an LTS image, monitoring, VPC/IPv6 where applicable,
backups, a non-root account and a tag-applied Cloud Firewall. See its
[production Droplet guide](https://docs.digitalocean.com/products/droplets/getting-started/recommended-droplet-setup/).

## 2. Bootstrap the host

Copy `deploy/bootstrap-ubuntu.sh` and `deploy/configure-swap.sh` to the same
directory on the Droplet while root login is still available, inspect them,
then run:

```sh
sudo env DEPLOY_PUBLIC_KEY='ssh-ed25519 AAAA... keysearcher-deploy' \
  sh ./bootstrap-ubuntu.sh
```

The script installs Docker Engine and the Compose plugin from Docker's signed Apt
repository, creates `keysearcher-deploy`, disables password and root SSH login,
prepares `/srv/keysearcher`, and configures a persistent 1 GiB swap file with
`vm.swappiness=10`. Swap is an emergency buffer against an abrupt out-of-memory
kill, not additional capacity for sustained application load. The account has
Docker and passwordless sudo access and is therefore a host-administrator
identity; protect its key accordingly. This follows Docker's supported
[Ubuntu repository installation](https://docs.docker.com/engine/install/ubuntu/),
not the convenience installation script.

Open a new terminal before closing the root session and verify:

```sh
ssh keysearcher-deploy@DROPLET_IPV4
docker version
docker compose version
test -w /srv/keysearcher
swapon --show
sysctl vm.swappiness
```

If the new login fails, retain the existing root session and inspect
`journalctl -u ssh`; do not weaken SSH authentication to make it work.

Install a separate human operator key in addition to the GitHub deployment key.
The following command authenticates with the deployment key created above and
forces installation of the explicitly named operator public key:

```sh
ssh-copy-id -f -i OPERATOR_PUBLIC_KEY_FILE \
  -o IdentityFile=keysearcher-deploy \
  keysearcher-deploy@DROPLET_IPV4
```

Verify that the operator's private key can open a new session before removing
any temporary copy of the deployment private key. List only public-key
fingerprints when diagnosing access:

```sh
ssh-keygen -lf ~/.ssh/authorized_keys
sudo sshd -T | grep -E \
  '^(passwordauthentication|kbdinteractiveauthentication|permitrootlogin|allowusers)'
```

Configure the host firewall after the new SSH session works. GitHub-hosted
Actions runners need public TCP 22 access. The SSH daemon still permits only the
`keysearcher-deploy` account with an installed public key; password,
keyboard-interactive and root authentication remain disabled:

```sh
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow 22/tcp comment 'key-only SSH admin and GitHub Actions'
sudo ufw allow 80/tcp comment 'HTTP certificate redirect'
sudo ufw allow 443/tcp comment HTTPS
sudo ufw allow 443/udp comment HTTP/3
sudo ufw --force enable
sudo ufw status verbose
```

Open another SSH session after enabling UFW. The DigitalOcean Cloud Firewall and
UFW are independent controls and must permit the same inbound services.

## 3. Configure secrets and image access

On the Droplet, copy `deploy/production.env.example` to
`/srv/keysearcher/.env`. Generate the cryptographic service secrets with
`openssl rand -hex 32`, set the real domain and email, then protect the file:

```sh
chmod 0600 /srv/keysearcher/.env
```

Use only hexadecimal for `POSTGRES_PASSWORD`; it is interpolated into a database
URL. Never commit `.env`, paste it into an issue, or include it in diagnostic
output. `deploy.sh` refuses an environment file that is not owned by the
deployment user with mode `0400` or `0600`, or which still contains a value from
the checked-in example.

The checked-in example also contains scheduler and protocol-retention limits.
Their defaults are suitable for ordinary deployments. Exceptionally fast
executors can report their full benchmark; the effective-rate ceiling only gives
them shorter assignments, so raise it only when the global active-executor product
still fits the validated rate-accounting bound. Daily backup maintenance applies
the configured idempotency and security-event retention after a successful
off-host snapshot.

### Private test-campaign preview

Set `KEYSEARCHER_TEST_ACCESS_KEY` to a unique password to enable
`/?test=true`. Store it in the project password manager and choose it using the
same policy as other administrator passwords; the application does not impose a
machine-token length. Without this setting the preview URL responds with 404.
An unauthorized browser receives a password form; after a successful POST,
Flask issues a secure, HTTP-only browser-session cookie. The password is sent in
the request body and excluded from the URL and cookie. Submissions are limited
per source address. Rotating the configured password invalidates every existing
preview session.

The ordinary website displays only campaigns approved with
`./deploy/admin.sh campaign-publish CAMPAIGN_SLUG`. Database migration leaves
all existing campaigns private. Confirm the intended campaign with
`campaign-status` before publishing it, and use `campaign-unpublish` to remove
it from the public site without changing its scheduler state.

### Prometheus metrics from an external network

The application exposes Prometheus text metrics at
`https://KEYSEARCHER_DOMAIN/metrics`. The route is disabled and responds with
404 until `KEYSEARCHER_METRICS_BEARER_TOKEN` is set. Generate an independent
token on the Droplet and add it to `/srv/keysearcher/.env`:

```sh
openssl rand -hex 32
```

Do not reuse the Flask secret, node credential pepper or a worker credential.
The next normal deployment recreates the application container with the new
value. To activate it immediately against the currently deployed image, run:

```sh
cd /srv/keysearcher
KEYSEARCHER_IMAGE=$(cat current-image) docker compose \
  --env-file .env -f compose.production.yaml up --detach --wait app
```

On `syrys`, store only the 64-character token in a file readable by the
Prometheus service account, for example
`/etc/prometheus/keysearcher-metrics.token` with mode `0400`. Add this scrape
job, substituting the real public DNS name:

```yaml
scrape_configs:
  - job_name: keysearcher
    scheme: https
    metrics_path: /metrics
    authorization:
      type: Bearer
      credentials_file: /etc/prometheus/keysearcher-metrics.token
    static_configs:
      - targets:
          - search.example.org
```

Reload Prometheus and confirm that the `keysearcher` target is up. The request
travels from the LAN to the Droplet on the existing public TCP 443 service;
PostgreSQL and the application container remain unexposed. Caddy supplies the
public certificate and forwards the authenticated request to the application.

Import `observability/grafana/keysearcher-dashboard.json` from Grafana's
**Dashboards > New > Import** page and select the Prometheus data source that
contains the `keysearcher` scrape job. The dashboard refreshes every 30 seconds
and initially shows seven days. Its first row contains the campaign's percent
complete, current effective rate, highest-ever rate, active nodes and active
executors. The remaining panels show progress, throughput and concurrency over
time, candidate coverage, per-active-node rate and heartbeat age. Historical
panels begin filling after Prometheus has collected samples; this deployment
does not backfill observations from before the scrape job was enabled.

Campaign-scoped series carry stable campaign ID, slug and kind labels, so a new
campaign does not overwrite the previous campaign's Grafana history. The
dashboard also reports the selected campaign identity, lifecycle state,
Prometheus scrape health and whether the control plane exported a campaign.

The scrape includes validated and allocated candidates, progress ratio, current
and peak rates, active executor and node counts, and per-node metrics for nodes
with an unexpired lease. Per-node labels contain the node UUID and its optional
public name. The number of labelled series is therefore bounded by the active
executor limit. Candidate keys and targets, worker credentials, executor IDs,
backend fingerprints and diagnostic evidence are excluded. Keep the token out
of Grafana dashboards, Prometheus labels, issue reports and command output; if it
is disclosed, replace it on both systems and recreate the application container.

Create a private Backblaze B2 bucket and a standard application key restricted
to that bucket. Use the S3-compatible API: the application key ID is
`BACKUP_ACCESS_KEY_ID`, and the application key is
`BACKUP_SECRET_ACCESS_KEY`. A bucket-restricted key may also need
`listAllBucketNames`; Restic needs permission to list, read, write and delete
objects for backup, restore and pruning. Do not use a master application key.

Copy the bucket's exact S3 endpoint from Backblaze and set
`RESTIC_REPOSITORY` in the form
`s3:https://s3.REGION.backblazeb2.com/BUCKET/keysearcher`. Configure the bucket
lifecycle to keep only the latest object version so Restic pruning does not
leave chargeable hidden versions indefinitely. See the
[Restic B2 guidance](https://restic.readthedocs.io/en/stable/030_preparing_a_new_repo.html#backblaze-b2)
and [Backblaze application-key mapping](https://www.backblaze.com/docs/cloud-storage-s3-compatible-app-keys).

Restic encrypts repository contents with `RESTIC_PASSWORD` before upload. Store
that password separately from the Droplet; losing it makes the backups
unrecoverable.

While the GHCR package is private, create a fine-grained token that can only read
the package, then authenticate once on the Droplet:

```sh
printf '%s' 'GHCR_TOKEN' | docker login ghcr.io --username 'GHCR_USER' --password-stdin
```

The host pulls completed images only; it does not need either source repository.

Administration is performed over the restricted SSH connection with the checked-
in wrapper. It selects the deployed image and application container, so operators
do not need to reproduce Compose arguments or database configuration:

```sh
cd /srv/keysearcher
./deploy/admin.sh campaign-list
./deploy/admin.sh campaign-status CAMPAIGN_SLUG
./deploy/admin.sh executor-list --all
./deploy/admin.sh diagnostic-result-list --executor EXECUTOR_UUID
./deploy/admin.sh assignment-result-list --campaign CAMPAIGN_SLUG \
  --backend hip --fingerprint CONFIGURATION_FINGERPRINT --accepted-only
./deploy/admin.sh candidate-list --campaign CAMPAIGN_SLUG --all-reports
./deploy/admin.sh administrative-event-list
```

When a provider defect may have affected accepted work, pause the campaign and
first review the exact result set with `assignment-result-list`. Then request
trusted rework using the same backend and fingerprint filters:

```sh
./deploy/admin.sh campaign-pause CAMPAIGN_SLUG
./deploy/admin.sh backend-results-rework --campaign CAMPAIGN_SLUG \
  --backend hip --fingerprint CONFIGURATION_FINGERPRINT --confirm
```

Add `--backend-version VERSION` to either command when only one provider build
is affected. The rework operation is audited, leaves node reputation unchanged,
and requires the campaign to remain paused while coverage is adjusted. Resume
the campaign after reviewing the command summary.

Use `./deploy/admin.sh --help` to list commands and
`./deploy/admin.sh COMMAND --help` for command-specific arguments. CLI access is
equivalent to application administration. Keep SSH key-only, regularly review
`~/.ssh/authorized_keys`, and do not expose Docker or a shell through the public
proxy.

## 4. Configure GitHub production deployment

Create a GitHub environment named `production`. Add these environment secrets:

- `DEPLOY_HOST`: the Droplet IP address;
- `DEPLOY_USER`: `keysearcher-deploy`;
- `DEPLOY_PRIVATE_KEY`: the complete dedicated private key; and
- `DEPLOY_KNOWN_HOSTS`: the Droplet's verified `ssh-keyscan -H` output.

Verify the host-key fingerprint through the DigitalOcean console before saving
`DEPLOY_KNOWN_HOSTS`; a network-observed key alone does not authenticate the host.
Keep the existing read-only `KEYSEARCHER_SUBMODULE_DEPLOY_KEY` repository secret
until both repositories become public. Environment approval is optional, but is
useful for the first staging and production deployments.

After the Droplet, secrets and GHCR login have been verified, create the
repository variable `ENABLE_PRODUCTION_DEPLOYMENT` with the exact value `true`.
Until then, `master` builds and publishes images but deliberately skips the
deployment job.

Every successful push to protected `master` now runs tests, publishes an image to
GHCR, addresses it by registry digest, uploads only the deployment assets, creates
a pre-migration backup on upgrades, applies migrations, reloads the checked-in
Caddy configuration, and waits for readiness.

## 5. First deployment and validation

Merge the deployment commit to protected `master` and watch the `CI` workflow.
The first run starts a new database and therefore has no pre-existing data to
back up. On the Droplet, verify:

```sh
cd /srv/keysearcher
KEYSEARCHER_IMAGE=$(cat current-image) docker compose \
  --env-file .env -f compose.production.yaml ps
curl --fail --silent --show-error https://KEYSEARCHER_DOMAIN/health/ready
curl --silent --show-error --head https://KEYSEARCHER_DOMAIN/
curl --silent --show-error --output /dev/null --write-out '%{http_code}\n' \
  --header 'Host: invalid.example' https://KEYSEARCHER_DOMAIN/health/live
ss -lnt
docker stats --no-stream
free -h
df -h /
journalctl -k | grep -i -E 'oom|out of memory' || true
```

Expect all three containers to be running, readiness to return
`{"status":"ok"}`, HTTPS to include the application's security headers, and no
public listener on port 5432. The invalid-host probe must return `421`; Caddy
requires the TLS Server Name Indication (SNI) value and HTTP `Host` header to
match, while Flask independently limits accepted host names. Each container
uses Docker's `json-file` logging
driver with five 10 MiB files, preventing unbounded logs from filling a small
Droplet disk. Caddy obtains and renews the certificate
automatically when DNS is correct and ports 80/443 are reachable; see the
[Caddy automatic HTTPS documentation](https://caddyserver.com/docs/automatic-https).
Record memory and disk use after the campaign and restore test. Resize the
Droplet before recovery work if normal operation leaves inadequate headroom.

Immediately after the first deployment, initialize the empty encrypted backup
repository and create the first snapshot:

```sh
cd /srv/keysearcher
KEYSEARCHER_IMAGE=$(cat current-image) \
KEYSEARCHER_HOST_UID=$(id -u) KEYSEARCHER_HOST_GID=$(id -g) \
  docker compose --profile maintenance \
  --env-file .env -f compose.production.yaml run --rm backup init
./deploy/backup.sh
./deploy/restore-test.sh
```

`backup.sh` must report both a local dump and a Restic snapshot.
`restore-test.sh` downloads the newest snapshot, creates a network-isolated
disposable PostgreSQL container and volume, restores with errors fatal, prints
row counts for the critical tables, and removes the disposable resources. Do not
start a test campaign until both commands pass.

Install and start the checked-in daily timer:

```sh
sudo install -m 0644 deploy/systemd/keysearcher-backup.service \
  /etc/systemd/system/
sudo install -m 0644 deploy/systemd/keysearcher-backup.timer \
  /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now keysearcher-backup.timer
systemctl list-timers keysearcher-backup.timer
```

Configure an external alert for a missing daily Restic snapshot. A failed unit is
also visible with `systemctl status keysearcher-backup.service` and
`journalctl -u keysearcher-backup.service`.

Create and run a bounded known-key test campaign before any recovery campaign.
Confirm that a real worker registers over HTTPS, completes work, reports the known
candidate privately, and appears on the public dashboard only after accepted
work.

## 6. Routine deployment and rollback

The normal release is: review and merge to `master`, confirm CI and deployment
success, check `/health/ready`, then record the image digest shown in
`/srv/keysearcher/current-image`. Deployment is serialized with a host lock.
After readiness succeeds, the deployment removes superseded images from the
application repository while preserving the current image and the one recorded
for rollback. Images belonging to PostgreSQL, Caddy and maintenance services
are outside this cleanup scope.

For a host created before swap setup was added, apply the checked-in operation
once after the deployment bundle has been uploaded:

```sh
sudo /srv/keysearcher/deploy/configure-swap.sh
swapon --show
free -h
```

The script is idempotent. Its default 1 GiB size can be changed only when first
creating the file by setting `KEYSEARCHER_SWAP_SIZE_MIB`; resizing an existing
swap file is a separate maintenance operation and must not be attempted while
the file is active.

To roll back application code to the previously healthy image:

```sh
/srv/keysearcher/deploy/rollback.sh
```

Rollback does not restore the database. Migrations must remain backwards
compatible for the rollback window. Rollback still creates and uploads a fresh
database backup, but skips protocol-retention maintenance because the current
application may be unable to start. It also leaves the current schema unchanged
instead of running migration code from the older image. The next scheduled
backup performs the deferred maintenance after service is healthy. If readiness
fails, inspect `docker compose logs app` and `docker compose logs proxy`; do not
restore a database merely for an application failure.

## 7. Backup and recovery gate

Run an encrypted off-host logical backup with:

```sh
/srv/keysearcher/deploy/backup.sh
gzip -t /srv/keysearcher/backups/keysearcher-*.sql.gz
/srv/keysearcher/deploy/restore-test.sh
```

The backup command verifies the dump, uploads it with Restic, and retains 14
daily, 8 weekly and 12 monthly snapshots. Snapshots are grouped by their stable
tag because each disposable maintenance container has a different hostname and
each dump has a timestamped path. The checked-in systemd timer runs it daily;
alert on a missing snapshot or non-zero unit exit. Quarterly, and immediately
before the recovery campaign, run the isolated restore test and review its
campaign, node,
work-unit, candidate and validation-event counts. Droplet snapshots are useful
whole-host recovery, but do not replace this logical, off-host, restore-tested
backup.

## 8. Staging acceptance checklist

Rehearse this entire runbook in a disposable DigitalOcean project. The same
engineer may perform the rehearsal, but every step must work without undocumented
intervention:

- first deployment and automatic second deployment;
- TLS, trusted-host rejection and security headers;
- Campaigns A and B with CPU workers;
- encrypted off-host backup and isolated restore;
- application rollback by digest; and
- host replacement using the recorded image and restored database.

Record every manual correction as a runbook defect and update the checked-in
instructions before production sign-off.
