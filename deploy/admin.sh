#!/bin/sh
# Run one audited Flask administration command in the deployed application.
set -eu

if [ "$#" -lt 1 ]; then
    echo "usage: admin.sh FLASK_COMMAND [ARGUMENT ...]" >&2
    exit 2
fi

deployment_dir=${KEYSEARCHER_DEPLOY_DIR:-/srv/keysearcher}
compose_file="$deployment_dir/compose.production.yaml"
environment_file="$deployment_dir/.env"
current_image_file="$deployment_dir/current-image"

for required_file in "$compose_file" "$environment_file" "$current_image_file"; do
    if [ ! -r "$required_file" ]; then
        echo "admin: cannot read $required_file" >&2
        exit 1
    fi
done

KEYSEARCHER_IMAGE=$(cat "$current_image_file")
export KEYSEARCHER_IMAGE

exec docker compose --env-file "$environment_file" -f "$compose_file" \
    exec -T app /app/.venv/bin/flask --app keysearcher_dash "$@"
