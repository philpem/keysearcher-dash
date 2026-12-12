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
| `DROPLET_IPV4` | Static public address assigned by DigitalOcean |
| `ADMIN_CIDR` | Source address allowed to reach SSH, normally `/32` |
| `DEPLOY_PUBLIC_KEY` | Dedicated Ed25519 public key used by GitHub Actions |
| `DEPLOY_PRIVATE_KEY` | Matching private key, stored only in GitHub |
| `CADDY_EMAIL` | Certificate-expiry contact address |
| `GHCR_USER` / `GHCR_TOKEN` | Read-only package credential for the Droplet |
| `RESTIC_REPOSITORY` | Spaces URL ending in the dedicated backup prefix |
| `RESTIC_PASSWORD` | Independent encryption secret held in the secret record |
| `SPACES_ACCESS_KEY_ID` | Key restricted to the backup Space |
| `SPACES_SECRET_ACCESS_KEY` | Matching Spaces secret |
| `ADMIN_OIDC_*` | Optional Keycloak client and immutable allowed administrator subject |

Generate a dedicated deployment key with `ssh-keygen -t ed25519 -f
keysearcher-deploy`. Do not reuse a personal SSH key.

## 1. Create the Droplet and firewall

In the DigitalOcean control panel:

1. Create an Ubuntu 24.04 LTS Basic Droplet with at least 2 GiB RAM and 50 GiB
   disk. Select the required region, enable monitoring, IPv6 and Droplet backups,
   and add the tag `keysearcher-production`.
2. Create a Cloud Firewall for that tag. Allow TCP 22 only from `ADMIN_CIDR`;
   allow TCP 80 and TCP/UDP 443 from all IPv4 and IPv6 sources. Leave outbound
   traffic allowed.
3. Create an `A` record from `KEYSEARCHER_DOMAIN` to `DROPLET_IPV4` and, if IPv6
   is in use, the corresponding `AAAA` record. Confirm both resolve before the
   first deployment.

DigitalOcean recommends an LTS image, monitoring, VPC/IPv6 where applicable,
backups, a non-root account and a tag-applied Cloud Firewall. See its
[production Droplet guide](https://docs.digitalocean.com/products/droplets/getting-started/recommended-droplet-setup/).

## 2. Bootstrap the host

Copy `deploy/bootstrap-ubuntu.sh` to the Droplet while root login is still
available, inspect it, then run:

```sh
sudo env DEPLOY_PUBLIC_KEY='ssh-ed25519 AAAA... keysearcher-deploy' \
  sh ./bootstrap-ubuntu.sh
```

The script installs Docker Engine and the Compose plugin from Docker's signed Apt
repository, creates `keysearcher-deploy`, disables password and root SSH login,
and prepares `/srv/keysearcher`. The account has Docker and passwordless sudo
access and is therefore a host-administrator identity; protect its key
accordingly. This follows Docker's supported
[Ubuntu repository installation](https://docs.docker.com/engine/install/ubuntu/),
not the convenience installation script.

Open a new terminal before closing the root session and verify:

```sh
ssh keysearcher-deploy@DROPLET_IPV4
docker version
docker compose version
test -w /srv/keysearcher
```

If the new login fails, retain the existing root session and inspect
`journalctl -u ssh`; do not weaken SSH authentication to make it work.

## 3. Configure secrets and image access

On the Droplet, copy `deploy/production.env.example` to
`/srv/keysearcher/.env`. Generate each 64-character hexadecimal secret with
`openssl rand -hex 32`, set the real domain and email, then protect the file:

```sh
chmod 0600 /srv/keysearcher/.env
```

Use only hexadecimal for `POSTGRES_PASSWORD`; it is interpolated into a database
URL. Never commit `.env`, paste it into an issue, or include it in diagnostic
output.

Create a private DigitalOcean Space in the chosen region and a restricted access
key for that Space. Set `RESTIC_REPOSITORY` in the form
`s3:https://REGION.digitaloceanspaces.com/BUCKET/keysearcher`; Restic encrypts all
repository contents with `RESTIC_PASSWORD` before upload. Store that password
separately from the Droplet—losing it makes the backups unrecoverable.

While the GHCR package is private, create a fine-grained token that can only read
the package, then authenticate once on the Droplet:

```sh
printf '%s' 'GHCR_TOKEN' | docker login ghcr.io --username 'GHCR_USER' --password-stdin
```

The host pulls completed images only; it does not need either source repository.

### Optional Keycloak administrator login

The initial web administration page is read-only; audited state changes still use
the Flask CLI over SSH. To enable login, create a confidential OpenID Connect
client in the chosen Keycloak realm with Standard Flow enabled and this exact
valid redirect URI:

```text
https://KEYSEARCHER_DOMAIN/admin/callback
```

Set all four `KEYSEARCHER_ADMIN_OIDC_*` values in `.env`. The metadata value is
the realm discovery URL, normally
`https://KEYCLOAK/realms/REALM/.well-known/openid-configuration`. The allowed
subjects value is a comma-separated allowlist of immutable `sub` claims, not
usernames or email addresses. For the initial single administrator, configure
exactly one subject. If any one value is missing, or the production metadata URL
is not HTTPS, the application refuses to start. Leave all four blank to keep the
web admin surface disabled.

After deployment, visit `https://KEYSEARCHER_DOMAIN/admin/`. An unauthenticated
request redirects to Keycloak; an authenticated but unlisted identity receives
HTTP 403. The application keeps only the subject and a display label in its
eight-hour, `/admin`-scoped secure session. It does not retain provider tokens.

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
a pre-migration backup on upgrades, applies migrations, and waits for readiness.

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
ss -lnt
```

Expect all three containers to be running, readiness to return
`{"status":"ok"}`, HTTPS to include the application's security headers, and no
public listener on port 5432. Caddy obtains and renews the certificate
automatically when DNS is correct and ports 80/443 are reachable; see the
[Caddy automatic HTTPS documentation](https://caddyserver.com/docs/automatic-https).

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

To roll back application code to the previously healthy image:

```sh
/srv/keysearcher/deploy/rollback.sh
```

Rollback does not restore the database. Migrations must remain backwards
compatible for the rollback window. If readiness fails, inspect `docker compose
logs app` and `docker compose logs proxy`; do not restore a database merely for an
application failure.

## 7. Backup and recovery gate

Run an encrypted off-host logical backup with:

```sh
/srv/keysearcher/deploy/backup.sh
gzip -t /srv/keysearcher/backups/keysearcher-*.sql.gz
/srv/keysearcher/deploy/restore-test.sh
```

The backup command verifies the dump, uploads it with Restic, and retains 14
daily, 8 weekly and 12 monthly snapshots. The checked-in systemd timer runs it
daily; alert on a missing snapshot or non-zero unit exit. Quarterly and immediately before the
recovery campaign, run the isolated restore test and review its campaign, node,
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
