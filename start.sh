#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

PORT="${PORT:-8123}"

if command -v python3 >/dev/null 2>&1; then
  PY=python3
elif command -v python >/dev/null 2>&1; then
  PY=python
else
  if command -v open >/dev/null 2>&1; then
    open "index.html"
  elif command -v xdg-open >/dev/null 2>&1; then
    xdg-open "index.html"
  fi
  echo "Python not found; opened index.html directly."
  exit 0
fi

CANVAS_PORT="$PORT" "$PY" server.py >/dev/null 2>&1 &
SERVER_PID=$!
sleep 1

URL="http://localhost:${PORT}/index.html"
if command -v open >/dev/null 2>&1; then
  open "$URL"
elif command -v xdg-open >/dev/null 2>&1; then
  xdg-open "$URL"
fi

echo "Canvas is running at: $URL"
echo "Press Ctrl+C to stop the local server."
trap 'kill "$SERVER_PID" 2>/dev/null || true' EXIT
wait "$SERVER_PID"
