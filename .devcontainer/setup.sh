#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

python -m venv .venv
# shellcheck disable=SC1091
source .venv/bin/activate
python -m pip install --quiet --upgrade pip
python -m pip install --quiet -e ".[dev]"

# Load the synthetic demo evidence so the dashboard has data on first run.
if [ ! -f data/pulse.db ]; then
  pulse init
  pulse import-evidence --event demo-weekend-2026-12 \
    --dir demo/evidence/demo-weekend-2026-12 \
    --name "Demo Weekend Showcase" --client "Demo Client" \
    --venue "Demo Venue, Maseru" --region Maseru --vat-rate 0 --closed
  pulse integrity --event demo-weekend-2026-12
  pulse mwep build --event demo-weekend-2026-12
fi

echo "Setup complete. Run: pulse serve"
