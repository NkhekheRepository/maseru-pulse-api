#!/usr/bin/env bash
# Start the local dashboard/API in the background of the codespace if it is not already running.
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck disable=SC1091
source .venv/bin/activate
if curl -fsS http://127.0.0.1:8430/health >/dev/null 2>&1; then
  exit 0
fi
nohup pulse serve --host 0.0.0.0 --port 8430 >/tmp/maseru-pulse-serve.log 2>&1 &
echo "Maseru Pulse dashboard starting on http://127.0.0.1:8430/ (forwarded port 8430)"
