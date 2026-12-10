#!/usr/bin/env bash
# Update Personal Money Hub on ZimaOS: pull new image, restart, health-check.
set -e
cd "$(dirname "$0")"

PORT="${PORT:-8080}"
# Pick up PORT from .env if present
if [ -f .env ]; then
  P=$(grep -E '^PORT=' .env | cut -d= -f2 || true)
  [ -n "$P" ] && PORT="$P"
fi

echo "Pulling latest image..."
docker compose pull
echo "Restarting..."
docker compose up -d

echo "Waiting for health check..."
for i in $(seq 1 30); do
  if curl -sf "http://localhost:${PORT}/health" >/dev/null 2>&1; then
    echo "✅ Personal Money Hub is up: http://<zima-ip>:${PORT}"
    exit 0
  fi
  sleep 2
done
echo "❌ App did not become healthy. Check logs: docker compose logs -f"
exit 1
