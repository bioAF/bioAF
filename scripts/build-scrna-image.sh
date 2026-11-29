#!/bin/bash
# Build and push the bioaf-scrna image from the recipe the running backend builds (plan 05E).
#
# Usage: ./scripts/build-scrna-image.sh <registry_url> <gcs|s3>
# Example: ./scripts/build-scrna-image.sh us-central1-docker.pkg.dev/my-project/bioaf-images gcs
#
# The build context is rendered fresh by backend/app/cli/render_scrna_image.py (the same Dockerfile and check script
# notebook_image_service uploads, with the named storage target's clients); docker/Dockerfile.bioaf-scrna is only its
# checked reference output. Prints the pushed digest: record it with the build as evidence, and launch by it.

set -euo pipefail

REGISTRY_URL="${1:-}"
STORAGE="${2:-}"
IMAGE_NAME="bioaf-scrna"
TAG="latest"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

if [ -z "$REGISTRY_URL" ] || { [ "$STORAGE" != gcs ] && [ "$STORAGE" != s3 ]; }; then
  echo "Usage: $0 <registry_url> <gcs|s3>"
  echo "Example: $0 us-central1-docker.pkg.dev/my-project/bioaf-images gcs"
  exit 1
fi

CONTEXT="$(mktemp -d)"
trap 'rm -rf "$CONTEXT"' EXIT
(cd "$REPO_ROOT/backend" && uv run --locked --no-dev python -m app.cli.render_scrna_image \
  --storage "$STORAGE" --output-dir "$CONTEXT/context")

case "$REGISTRY_URL" in
  *-docker.pkg.dev/*|gcr.io/*)
    REGISTRY_HOST=$(echo "$REGISTRY_URL" | cut -d'/' -f1)
    echo "Authenticating Docker to ${REGISTRY_HOST}..."
    gcloud auth configure-docker "$REGISTRY_HOST"
    ;;
esac

echo "Building ${IMAGE_NAME}:${TAG} for linux/amd64..."
docker build --platform linux/amd64 -t "${REGISTRY_URL}/${IMAGE_NAME}:${TAG}" "$CONTEXT/context"

echo "Pushing to ${REGISTRY_URL}/${IMAGE_NAME}:${TAG}..."
docker push "${REGISTRY_URL}/${IMAGE_NAME}:${TAG}"

DIGEST_REF="$(docker inspect --format '{{index .RepoDigests 0}}' "${REGISTRY_URL}/${IMAGE_NAME}:${TAG}")"
echo ""
echo "Image pushed: ${DIGEST_REF}"
echo "Record this digest with the build evidence; sessions should launch ${DIGEST_REF}."
