#!/usr/bin/env bash
set -euo pipefail

HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8001}"
BASE_URL="http://${HOST}:${PORT}"

echo "[smoke] starting backend: ${BASE_URL}"
uvicorn backend.app.main:app --host "${HOST}" --port "${PORT}" --log-level warning >/dev/null 2>&1 &
SERVER_PID="$!"

cleanup() {
  if kill -0 "${SERVER_PID}" >/dev/null 2>&1; then
    kill "${SERVER_PID}" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

echo "[smoke] waiting for /health"
for _ in $(seq 1 80); do
  if curl -sf "${BASE_URL}/health" >/dev/null; then
    break
  fi
  sleep 0.1
done

echo "[smoke] checking frontend HTML includes map engine switch"
curl -sf "${BASE_URL}/" | grep -q 'id="map-engine"'
curl -sf "${BASE_URL}/" | grep -q 'map/maplibre/engine.js'

echo "[smoke] checking MapLibre URL parameter path"
curl -sf "${BASE_URL}/?map=maplibre" | grep -q 'id="map-engine"'

echo "[smoke] OK"



