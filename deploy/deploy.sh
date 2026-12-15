#!/bin/sh
# Activate one immutable application image after a protected deployment or rollback.
set -eu

operation=deploy
case "$#" in
    1)
        image=$1
        ;;
    2)
        if [ "$1" != "--rollback" ]; then
            echo "usage: deploy.sh [--rollback] IMAGE@sha256:DIGEST" >&2
            exit 2
        fi
        operation=rollback
        image=$2
        ;;
    *)
        echo "usage: deploy.sh [--rollback] IMAGE@sha256:DIGEST" >&2
        exit 2
        ;;
esac
case "$image" in
    ghcr.io/*@sha256:*) ;;
    *)
        echo "deploy: image must be an immutable ghcr.io digest" >&2
        exit 2
        ;;
esac

deployment_dir=${KEYSEARCHER_DEPLOY_DIR:-/srv/keysearcher}
compose_file="$deployment_dir/compose.production.yaml"
environment_file="$deployment_dir/.env"
lock_file="$deployment_dir/deploy.lock"
previous_image=""

if [ ! -r "$environment_file" ]; then
    echo "deploy: cannot read $environment_file" >&2
    exit 1
fi
if [ ! -r "$compose_file" ]; then
    echo "deploy: cannot read $compose_file" >&2
    exit 1
fi
environment_mode=$(stat -c '%a' "$environment_file")
case "$environment_mode" in
    400|600) ;;
    *)
        echo "deploy: $environment_file must have mode 0400 or 0600" >&2
        exit 1
        ;;
esac
environment_owner=$(stat -c '%u' "$environment_file")
if [ "$environment_owner" -ne "$(id -u)" ]; then
    echo "deploy: $environment_file must be owned by the deployment user" >&2
    exit 1
fi
if grep -Eq 'replace-with-|example\.org|example-bucket|test-only-' \
    "$environment_file"; then
    echo "deploy: $environment_file still contains example values" >&2
    exit 1
fi

exec 9>"$lock_file"
if ! flock -n 9; then
    echo "deploy: another deployment holds $lock_file" >&2
    exit 1
fi

export KEYSEARCHER_IMAGE="$image"
if [ -r "$deployment_dir/current-image" ]; then
    previous_image=$(cat "$deployment_dir/current-image")
fi
docker compose --env-file "$environment_file" -f "$compose_file" pull app
docker compose --env-file "$environment_file" -f "$compose_file" \
    up --detach --wait database
if [ -r "$deployment_dir/current-image" ]; then
    if [ "$operation" = rollback ]; then
        "$deployment_dir/deploy/backup.sh" --skip-application-maintenance
    else
        "$deployment_dir/deploy/backup.sh"
    fi
else
    echo "deploy: first deployment has no existing database backup to create"
fi
if [ "$operation" = rollback ]; then
    # Production migrations are required to remain backwards compatible for the
    # rollback window. Running migration code from an older image would make the
    # database state depend on the image selected for recovery.
    echo "deploy: rollback leaves the current database schema unchanged"
else
    docker compose --env-file "$environment_file" -f "$compose_file" \
        run --rm --no-deps app /app/.venv/bin/alembic upgrade head
fi
docker compose --env-file "$environment_file" -f "$compose_file" \
    up --detach --remove-orphans
# Compose does not restart a running container when only a bind-mounted file
# changes. Reload Caddy explicitly so a deployment cannot report success while
# the proxy continues serving an older checked-in configuration.
docker compose --env-file "$environment_file" -f "$compose_file" \
    exec -T proxy caddy reload --config /etc/caddy/Caddyfile

attempt=0
until [ "$attempt" -ge 24 ]; do
    if docker compose --env-file "$environment_file" -f "$compose_file" \
        exec -T app /app/.venv/bin/python -c \
        "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health/ready', timeout=3)"; then
        if [ -n "$previous_image" ] && [ "$previous_image" != "$image" ]; then
            printf '%s\n' "$previous_image" >"$deployment_dir/previous-image"
        fi
        printf '%s\n' "$image" >"$deployment_dir/current-image"
        "$deployment_dir/deploy/prune-application-images.sh" \
            "$image" "$previous_image"
        echo "deploy: application is ready at $image"
        exit 0
    fi
    attempt=$((attempt + 1))
    sleep 5
done

echo "deploy: readiness failed for $image" >&2
docker compose --env-file "$environment_file" -f "$compose_file" ps >&2
exit 1
