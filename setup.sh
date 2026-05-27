#!/usr/bin/env bash
# Idempotent bootstrap for interview-coach on a fresh Mac.
# Re-runnable; skips steps that are already done.
set -euo pipefail

cd "$(dirname "$0")"
COACH_DIR="$(pwd)"

echo "─── interview-coach setup ───"

# 1. Verify claude CLI exists
if ! command -v claude >/dev/null 2>&1; then
  echo "ERROR: 'claude' binary not found on PATH. Install Claude Code first."
  exit 1
fi
echo "✓ claude CLI found at $(which claude)"

# 2. Verify Python 3.10+ (for kokoro). Install python@3.12 via brew if needed.
NEED_PY=0
if ! command -v python3.12 >/dev/null 2>&1; then
  if ! command -v python3.11 >/dev/null 2>&1; then
    if ! command -v python3.10 >/dev/null 2>&1; then
      NEED_PY=1
    fi
  fi
fi

if [ "$NEED_PY" = "1" ]; then
  if ! command -v brew >/dev/null 2>&1; then
    echo "ERROR: need Python 3.10+ but brew not installed."
    exit 1
  fi
  echo "→ installing python@3.12 via brew (this may take a minute)..."
  brew install python@3.12
fi

PY=$(command -v python3.12 || command -v python3.11 || command -v python3.10)
echo "✓ using python: $PY ($($PY --version))"

# 3. Create venv and install kokoro
if [ ! -x ".venv/bin/python" ]; then
  echo "→ creating .venv/..."
  "$PY" -m venv .venv
fi
echo "✓ venv ready"

source .venv/bin/activate
pip install --quiet --upgrade pip

if ! .venv/bin/python -c "import kokoro_onnx" 2>/dev/null; then
  echo "→ installing kokoro-onnx + soundfile (~250 MB)..."
  pip install --quiet kokoro-onnx soundfile
fi
echo "✓ kokoro-onnx installed"

# 3b. Voice-in stack: faster-whisper + sounddevice + webrtcvad
if ! .venv/bin/python -c "import faster_whisper, sounddevice, webrtcvad" 2>/dev/null; then
  echo "→ installing voice-in stack (faster-whisper + sounddevice + webrtcvad ~150 MB)..."
  pip install --quiet faster-whisper sounddevice webrtcvad-wheels
fi
echo "✓ voice-in stack installed"

# 4. Download model + voices if missing
mkdir -p models
if [ ! -s "models/kokoro-v1.0.onnx" ]; then
  echo "→ downloading kokoro-v1.0.onnx (~310 MB)..."
  curl -fL --progress-bar \
    -o models/kokoro-v1.0.onnx \
    "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx"
fi
echo "✓ model: $(du -h models/kokoro-v1.0.onnx | cut -f1)"

if [ ! -s "models/voices-v1.0.bin" ]; then
  echo "→ downloading voices-v1.0.bin (~27 MB)..."
  curl -fL --progress-bar \
    -o models/voices-v1.0.bin \
    "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin"
fi
echo "✓ voices: $(du -h models/voices-v1.0.bin | cut -f1)"

# 5. Optional fallbacks (edge-tts, piper-tts) — install via user pip if missing
if ! command -v edge-tts >/dev/null 2>&1 && ! [ -x "$HOME/Library/Python/3.9/bin/edge-tts" ]; then
  echo "→ installing edge-tts fallback..."
  python3 -m pip install --user --quiet edge-tts || true
fi

if ! command -v piper >/dev/null 2>&1 && ! [ -x "$HOME/Library/Python/3.9/bin/piper" ]; then
  echo "→ installing piper-tts fallback..."
  python3 -m pip install --user --quiet piper-tts || true
fi

# 6. Pre-warm whisper model so the first real --mic session doesn't lag
echo "→ pre-warming whisper base.en (~74 MB if not cached)..."
.venv/bin/python - <<'PY' || true
from faster_whisper import WhisperModel
WhisperModel("Systran/faster-whisper-base.en", compute_type="int8")
PY
echo "✓ whisper ready"

# 7. Verify smoke test
echo
echo "→ running smoke test..."
echo "quit" | ./run.sh > /tmp/coach-smoke.log 2>&1 || true
if grep -q "voice: kokoro" /tmp/coach-smoke.log; then
  echo "✓ kokoro is the active backend"
elif grep -q "voice: edge-tts" /tmp/coach-smoke.log; then
  echo "✓ edge-tts is the active backend (kokoro fell through)"
else
  echo "⚠ smoke test did not detect a backend — check manually"
fi

echo
echo "─── ready ───"
echo "voice-to-voice rehearsal:  ./run.sh --mic"
echo "push-to-talk variant:      ./run.sh --ptt"
echo "keyboard mode (default):   ./run.sh"
echo
echo "during a session:"
echo "      /coach   → live grade on the last exchange"
echo "      /text    → switch to keyboard mid-session"
echo "      /mic     → switch back to voice mid-session"
echo "      quit     → exit and run the debrief"
