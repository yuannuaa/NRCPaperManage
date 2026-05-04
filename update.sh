#!/bin/bash
set -e

IMAGE="vibetooler/paperlist"
TAG="${1:-latest}"

cd "$(dirname "$0")"

echo "[1/3] Building image: ${IMAGE}:latest"
docker compose build

if [ "$TAG" != "latest" ]; then
  echo "[2/3] Tagging as ${IMAGE}:${TAG}"
  docker tag "${IMAGE}:latest" "${IMAGE}:${TAG}"
  echo "[3/3] Pushing to Docker Hub"
  docker push "${IMAGE}:${TAG}"
fi
docker push "${IMAGE}:latest"

echo "Restarting container"
docker compose down
docker compose up -d

echo "Done. Running: ${IMAGE}:latest"
echo "Logs: docker compose logs -f"
