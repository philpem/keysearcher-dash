#!/bin/sh
# Create one owner-readable logical backup before a deployment or on schedule.
# This local copy is a recovery input, not a substitute for off-host storage.
set -eu

run_application_maintenance=true
case "$#" in
    0) ;;
    1)
        if [ "$1" != "--skip-application-maintenance" ]; then
            echo "usage: backup.sh [--skip-application-maintenance]" >&2
            exit 2
        fi
        run_application_maintenance=false
        ;;
    *)
        echo "usage: backup.sh [--skip-application-maintenance]" >&2
        exit 2
        ;;
esac

deployment_dir=${KEYSEARCHER_DEPLOY_DIR:-/srv/keysearcher}
backup_dir=${KEYSEARCHER_BACKUP_DIR:-/srv/keysearcher/backups}
compose_file="$deployment_dir/compose.production.yaml"
environment_file="$deployment_dir/.env"
retention_days=${KEYSEARCHER_BACKUP_RETENTION_DAYS:-14}
current_image_file="$deployment_dir/current-image"

if [ ! -r "$environment_file" ]; then
    echo "backup: cannot read $environment_file" >&2
    exit 1
fi
if [ ! -r "$current_image_file" ]; then
    echo "backup: no deployed image is recorded in $current_image_file" >&2
    exit 1
fi
if [ -z "$backup_dir" ] || [ "$backup_dir" = "/" ]; then
    echo "backup: refusing unsafe backup directory '$backup_dir'" >&2
    exit 1
fi
case "$retention_days" in
    ''|*[!0-9]*)
        echo "backup: retention days must be a non-negative integer" >&2
        exit 1
        ;;
esac
KEYSEARCHER_IMAGE=$(cat "$current_image_file")
export KEYSEARCHER_IMAGE
KEYSEARCHER_HOST_UID=$(id -u)
KEYSEARCHER_HOST_GID=$(id -g)
export KEYSEARCHER_HOST_UID KEYSEARCHER_HOST_GID

umask 077
mkdir -p "$backup_dir"
timestamp=$(date -u +%Y%m%dT%H%M%SZ)
temporary_sql="$backup_dir/.keysearcher-$timestamp.sql.tmp"
temporary_gzip="$backup_dir/.keysearcher-$timestamp.sql.gz.tmp"
destination="$backup_dir/keysearcher-$timestamp.sql.gz"

cleanup() {
    rm -f "$temporary_sql" "$temporary_gzip"
}
trap cleanup EXIT HUP INT TERM

docker compose --env-file "$environment_file" -f "$compose_file" \
    exec -T database pg_dump --username=keysearcher \
    --dbname=keysearcher --format=plain --no-owner --no-privileges \
    >"$temporary_sql"

if [ ! -s "$temporary_sql" ]; then
    echo "backup: pg_dump produced an empty file" >&2
    exit 1
fi
gzip -9 -c "$temporary_sql" >"$temporary_gzip"
gzip -t "$temporary_gzip"
mv "$temporary_gzip" "$destination"
rm -f "$temporary_sql"
sha256sum "$destination" >"$destination.sha256"

backup_name=$(basename "$destination")
docker compose --profile maintenance --env-file "$environment_file" \
    -f "$compose_file" run --rm backup \
    backup --group-by tags --tag keysearcher-database \
    "/backups/$backup_name"
# Maintenance containers have a new hostname on every run. Group by the stable
# tag alone: both the hostname and timestamped dump path change on every run.
# This prevents one otherwise-identical group per disposable container.
docker compose --profile maintenance --env-file "$environment_file" \
    -f "$compose_file" run --rm backup \
    forget --group-by tags --tag keysearcher-database \
    --keep-daily 14 --keep-weekly 8 \
    --keep-monthly 12 --prune

# Prune live protocol bookkeeping only after an encrypted off-host snapshot
# succeeds. Rollback deliberately skips this application-dependent maintenance:
# its purpose is to recover when the current application cannot start. The next
# scheduled backup or deployment performs the deferred prune after service is
# healthy again.
if [ "$run_application_maintenance" = false ]; then
    echo "backup: skipping application maintenance for rollback"
else
    # During the deployment that first introduces this command, the backup still
    # runs inside the previous image. Feature detection preserves that rolling-
    # upgrade boundary. A failed inspection remains fatal for normal backups.
    if ! command_list=$("$deployment_dir/deploy/admin.sh" --help); then
        echo "backup: could not inspect running application commands" >&2
        exit 1
    fi
    if printf '%s\n' "$command_list" | grep -q '^  protocol-retention-prune '; then
        "$deployment_dir/deploy/admin.sh" protocol-retention-prune
    else
        echo "backup: running image has no protocol retention command; skipping prune"
    fi
fi

find "$backup_dir" -type f -name 'keysearcher-*.sql.gz*' \
    -mtime "+$retention_days" -delete
trap - EXIT HUP INT TERM
echo "backup: created $destination"
