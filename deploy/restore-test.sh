#!/bin/sh
# Restore the newest encrypted backup into an isolated disposable PostgreSQL.
set -eu

deployment_dir=${KEYSEARCHER_DEPLOY_DIR:-/srv/keysearcher}
compose_file="$deployment_dir/compose.production.yaml"
environment_file="$deployment_dir/.env"
restore_base=${KEYSEARCHER_RESTORE_DIR:-$deployment_dir/restore}
postgres_image=postgres:18.7-alpine3.24@sha256:ac1095d3d8f13389d89c7e136adc59e9052b550bb5be1cd5f32348e81502a35a
current_image_file="$deployment_dir/current-image"

if [ ! -r "$environment_file" ] || [ ! -r "$compose_file" ] || \
    [ ! -r "$current_image_file" ]; then
    echo "restore-test: deployment configuration is incomplete" >&2
    exit 1
fi
KEYSEARCHER_IMAGE=$(cat "$current_image_file")
export KEYSEARCHER_IMAGE
KEYSEARCHER_HOST_UID=$(id -u)
KEYSEARCHER_HOST_GID=$(id -g)
export KEYSEARCHER_HOST_UID KEYSEARCHER_HOST_GID

umask 077
mkdir -p "$restore_base"
if [ ! -w "$restore_base" ]; then
    echo "restore-test: restore directory is not writable: $restore_base" >&2
    exit 1
fi
restore_dir=$(mktemp -d "$restore_base/restore-test.XXXXXX")
identifier=$(basename "$restore_dir" | tr -cd 'A-Za-z0-9_.-')
container="keysearcher-$identifier"
volume="keysearcher-$identifier"
case "$container" in
    keysearcher-restore-test.*) ;;
    *)
        echo "restore-test: generated unsafe resource name" >&2
        exit 1
        ;;
esac

cleanup() {
    docker rm --force "$container" >/dev/null 2>&1 || true
    docker volume rm "$volume" >/dev/null 2>&1 || true
    rm -rf "$restore_dir"
}
trap cleanup EXIT HUP INT TERM

export KEYSEARCHER_RESTORE_DIR="$restore_base"
docker compose --profile maintenance --env-file "$environment_file" \
    -f "$compose_file" run --rm backup restore latest \
    --target "/restore/$identifier"
dump=$(find "$restore_dir" -type f -name 'keysearcher-*.sql.gz' \
    -print | sort | tail -n 1)
if [ -z "$dump" ]; then
    echo "restore-test: Restic snapshot contains no database dump" >&2
    exit 1
fi
gzip -t "$dump"

docker volume create "$volume" >/dev/null
docker run --detach --name "$container" \
    --network none \
    --env POSTGRES_DB=keysearcher_restore \
    --env POSTGRES_USER=keysearcher \
    --env POSTGRES_PASSWORD=restore-test-only \
    --volume "$volume:/var/lib/postgresql" \
    "$postgres_image" >/dev/null

attempt=0
# pg_isready reports only whether the server accepts connections; it can return
# success during image initialisation before POSTGRES_DB has been created. Probe
# the disposable database itself so the restore cannot race that bootstrap step.
until docker exec "$container" psql \
    --username=keysearcher --dbname=keysearcher_restore \
    --tuples-only --no-align --command='SELECT 1' >/dev/null 2>&1; do
    attempt=$((attempt + 1))
    if [ "$attempt" -ge 30 ]; then
        echo "restore-test: isolated PostgreSQL database did not become ready" >&2
        exit 1
    fi
    sleep 1
done

gzip -dc "$dump" | docker exec -i "$container" psql \
    --username=keysearcher --dbname=keysearcher_restore --set=ON_ERROR_STOP=1 \
    >/dev/null
docker exec "$container" psql --tuples-only --no-align \
    --username=keysearcher --dbname=keysearcher_restore \
    --command="SELECT 'campaign=' || count(*) FROM campaign
              UNION ALL SELECT 'node=' || count(*) FROM node
              UNION ALL SELECT 'work_unit=' || count(*) FROM work_unit
              UNION ALL SELECT 'candidate_report=' || count(*) FROM candidate_report
              UNION ALL SELECT 'validation_event=' || count(*) FROM validation_event;"
echo "restore-test: newest off-host snapshot restored successfully"
