#!/bin/sh
# Remove superseded application images while preserving deploy and rollback.
set -eu

if [ "$#" -lt 1 ] || [ "$#" -gt 2 ]; then
    echo "usage: prune-application-images.sh CURRENT_IMAGE [PREVIOUS_IMAGE]" >&2
    exit 2
fi

current_image=$1
previous_image=${2:-}
case "$current_image" in
    ghcr.io/*@sha256:*) ;;
    *)
        echo "prune-images: current image must be an immutable ghcr.io digest" >&2
        exit 2
        ;;
esac
repository=${current_image%@sha256:*}
if [ -n "$previous_image" ]; then
    case "$previous_image" in
        "$repository"@sha256:*) ;;
        *)
            echo "prune-images: previous image must use repository $repository" >&2
            exit 2
            ;;
    esac
fi

# Inspect every local image for this application repository. An image can have
# more than one repository digest, so decide from the complete digest set
# rather than parsing one `docker image ls --digests` row.
docker image ls --all --quiet --no-trunc "$repository" | sort -u |
    while IFS= read -r image_id; do
        if [ -z "$image_id" ]; then
            continue
        fi
        repository_digests=$(
            docker image inspect --format \
                '{{range .RepoDigests}}{{println .}}{{end}}' "$image_id"
        )
        if printf '%s\n' "$repository_digests" | grep -Fqx "$current_image"; then
            continue
        fi
        if [ -n "$previous_image" ] && \
            printf '%s\n' "$repository_digests" | grep -Fqx "$previous_image"; then
            continue
        fi
        echo "prune-images: removing superseded image $image_id"
        docker image rm "$image_id"
    done
