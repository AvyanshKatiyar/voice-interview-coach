#!/usr/bin/env bash
# Launch the Electron interview-coach app.
# Spawns the Python coach as a subprocess; UI handles push-to-talk + state.
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -d node_modules ]; then
  echo "→ installing electron (~80MB, one-time)..."
  npm install --silent
fi
exec ./node_modules/.bin/electron .
