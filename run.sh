#!/usr/bin/env bash
# Launcher for the voice-driven mock-interview coach.
# Usage:
#   ./run.sh --mic     # PURE VOICE — speak; bot speaks back; say "quit" to end
#   ./run.sh --ptt     # push-to-talk; Enter to start/stop recording
#   ./run.sh           # keyboard input (still gets voice output)
#   ./run.sh --say     # force macOS `say` instead of kokoro (lower quality)
#   ./run.sh --no-tts  # silent / text only
set -euo pipefail
cd "$(dirname "$0")"
# Make piper / edge-tts (pip --user installs) findable via shutil.which.
export PATH="$HOME/Library/Python/3.9/bin:$PATH"
# Run coach.py with the venv Python so kokoro + faster-whisper + sounddevice +
# webrtcvad all import natively. Falls back to system python3 only if venv is
# missing (i.e., before setup.sh has run).
if [ -x ".venv/bin/python" ]; then
  exec .venv/bin/python coach.py "$@"
else
  echo "warning: .venv missing — run ./setup.sh first. Using system python3 (no voice-in / no kokoro)" >&2
  exec python3 coach.py "$@"
fi
