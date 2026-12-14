#!/bin/sh
# Replace the application with the last known image; do not restore the database.
set -eu

deployment_dir=${KEYSEARCHER_DEPLOY_DIR:-/srv/keysearcher}
previous_file="$deployment_dir/previous-image"
if [ ! -r "$previous_file" ]; then
    echo "rollback: no previous image has been recorded" >&2
    exit 1
fi

previous_image=$(cat "$previous_file")
echo "rollback: deploying previously healthy image $previous_image"
exec "$deployment_dir/deploy/deploy.sh" --rollback "$previous_image"
