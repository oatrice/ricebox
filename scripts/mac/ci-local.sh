#!/usr/bin/env bash
# Run the same checks as .gitlab-ci.yml on a Mac, inside Docker.
# Usage: scripts/mac/ci-local.sh
# Env:   CI_IMAGE (default python:3.12-slim)
set -euo pipefail

cd "$(dirname "$0")/../.."

IMAGE="${CI_IMAGE:-python:3.12-slim}"
CMD='python3 -m unittest discover -s tests -v && python3 -m compileall -q google_multi bin'

if ! command -v docker >/dev/null 2>&1; then
  echo "ERROR: docker not found. Install Docker Desktop for Mac." >&2
  exit 2
fi

if ! docker info >/dev/null 2>&1; then
  echo "ERROR: Docker is not running. Start Docker Desktop and retry." >&2
  exit 2
fi

echo "==> Running CI in Docker image: $IMAGE"
# The test job is offline: no network and a fresh image pull.
exec docker run --rm \
  --pull=always \
  --network none \
  -v "$PWD":/src \
  -w /src \
  "$IMAGE" \
  sh -c "$CMD"
