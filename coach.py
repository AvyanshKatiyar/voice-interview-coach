#!/usr/bin/env python3
"""Voice-AI mock interviewer for the PM-role mock interview.

Pipes user input through the Claude Code CLI under a interviewer role
prompt and speaks the reply via macOS `say`. No OpenAI tokens involved.

Usage:
  python3 coach.py [--text-only] [--voice samantha|karen] [--no-tts]

The first turn starts a fresh claude session with --session-id; every later
turn resumes via --resume so the conversation has memory across the rehearsal.
Transcripts get saved to ./sessions/<timestamp>/transcript.md.
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import uuid
from pathlib import Path

# listener (voice-in) is optional — only loaded when --voice / --ptt is set
_listener = None

def _load_listener():
    global _listener
    if _listener is None:
        try:
            import listener  # type: ignore
            _listener = listener
        except Exception as e:
            print(yellow(f"  [voice-in unavailable: {e}]"))
            print(yellow("  [run setup.sh to install faster-whisper + sounddevice + webrtcvad]"))
            return None
    return _listener

ROOT = Path(__file__).resolve().parent
SYSTEM_PROMPT_PATH = ROOT / "system-prompt.md"
COACH_PROMPT_PATH = ROOT / "coach-prompt.md"
PROMPTS_DIR = ROOT / "prompts"
SESSIONS_DIR = ROOT / "sessions"


def resolve_prompts(mode: str) -> tuple[Path, Path]:
    """Pick the system + coach prompt paths for a mode, with backward-compat fallback.

    Order: prompts/system-<mode>.md → prompts/system-full.md → system-prompt.md
    """
    sys_candidate = PROMPTS_DIR / f"system-{mode}.md"
    coach_candidate = PROMPTS_DIR / f"coach-{mode}.md"
    sys_fallback = PROMPTS_DIR / "system-full.md"
    coach_fallback = PROMPTS_DIR / "coach-full.md"

    sys_path = (
        sys_candidate if sys_candidate.exists()
        else sys_fallback if sys_fallback.exists()
        else SYSTEM_PROMPT_PATH
    )
    coach_path = (
        coach_candidate if coach_candidate.exists()
        else coach_fallback if coach_fallback.exists()
        else COACH_PROMPT_PATH
    )
    return sys_path, coach_path

# TTS cascade: kokoro (SOTA local neural) → edge-tts (online neural) → piper → say.
# kokoro runs in a venv with python 3.12 (the system python is 3.9, kokoro needs ≥3.10).
KOKORO_VENV_PYTHON = Path(__file__).resolve().parent / ".venv/bin/python"
KOKORO_MODEL = Path(__file__).resolve().parent / "models/kokoro-v1.0.onnx"
KOKORO_VOICES = Path(__file__).resolve().parent / "models/voices-v1.0.bin"
DEFAULT_KOKORO_VOICE = "am_michael"  # American male; swap freely (54 voices available)
# Other strong kokoro picks:
#   am_adam        am_michael      am_eric         am_liam       am_onyx       (US male)
#   af_heart       af_bella        af_nicole       af_sarah      af_sky        (US female)
#   bm_george      bm_lewis        bm_fable                                    (UK male)
#   bf_emma        bf_isabella     bf_lily                                     (UK female)

# edge-tts hits Microsoft's free public Edge-browser endpoint — no auth, no payment.
EDGE_TTS_BIN_CANDIDATES = [
    Path.home() / "Library/Python/3.9/bin/edge-tts",
    Path("/opt/homebrew/bin/edge-tts"),
    Path("/usr/local/bin/edge-tts"),
]
DEFAULT_EDGE_VOICE = "en-IN-PrabhatNeural"  # Indian English male — natural Interviewer
# Other strong picks:
#   en-IN-NeerjaNeural          (Indian English female)
#   en-IN-NeerjaExpressiveNeural (more expressive Indian female)
#   en-US-JennyNeural           (clean US female, very natural)
#   en-US-GuyNeural             (US male, conversational)
#   en-GB-RyanNeural            (UK male, friendly)
# Run `edge-tts --list-voices` to browse the full catalogue.

PIPER_BIN_CANDIDATES = [
    Path.home() / "Library/Python/3.9/bin/piper",
    Path("/opt/homebrew/bin/piper"),
    Path("/usr/local/bin/piper"),
]
PIPER_VOICE_DIR = Path.home() / "Library/Application Support/piper-voices"
DEFAULT_PIPER_VOICE = PIPER_VOICE_DIR / "en_US-amy-medium.onnx"


def banner(text: str) -> str:
    return f"\n\033[1;36m{text}\033[0m\n"


def green(text: str) -> str:
    return f"\033[1;32m{text}\033[0m"


def yellow(text: str) -> str:
    return f"\033[1;33m{text}\033[0m"


def call_claude(
    user_msg: str,
    *,
    session_id: str,
    first_turn: bool,
    system_prompt: str,
    model: str | None = None,
) -> str:
    """Call the Claude Code CLI in --print mode and return the trimmed reply."""
    # Note: --bare would strip OAuth auth (it requires ANTHROPIC_API_KEY in env);
    # the user is OAuth-authenticated, so we deliberately omit --bare here.
    cmd = ["claude", "--print"]
    if model:
        cmd += ["--model", model]
    if first_turn:
        cmd += [
            "--session-id", session_id,
            "--system-prompt", system_prompt,
        ]
    else:
        cmd += ["--resume", session_id]

    try:
        result = subprocess.run(
            cmd,
            input=user_msg,
            capture_output=True,
            text=True,
            timeout=120,
            encoding="utf-8",
        )
    except subprocess.TimeoutExpired:
        return "[claude timed out — try again]"

    if result.returncode != 0:
        err = (result.stderr or "").strip()[:400]
        return f"[claude exited {result.returncode}: {err}]"

    return (result.stdout or "").strip()


# --- Streaming Claude → sentence queue → TTS pipeline ---------------------
# This is the latency win: we stream Claude's output, peel sentences off as
# they complete, and synthesize+play each one while Claude is still generating
# the rest. Total perceived wait ≈ Claude TTFT + first-sentence TTS instead
# of (full Claude response time) + (full TTS render time).
#
# Persistent-subprocess mode (ClaudeSession) goes one further: Claude is
# spawned ONCE with --input-format=stream-json + --output-format=stream-json,
# then every turn writes a JSON message to stdin and reads events off stdout.
# This pays the ~7s CLI cold start ONCE per app launch, not per turn —
# subsequent turns drop to ~2.5s total.

import json as _json
import queue as _queue
import re as _re
import threading as _threading

# Sentence boundary: punctuation followed by whitespace OR end of string.
_SENT_BOUND = _re.compile(r"([^.!?\n]+[.!?])(\s+|$)")


def _peel_sentences(buf: str) -> tuple[list[str], str]:
    """Pull complete sentences out of a running text buffer.

    Returns (sentences, remainder). Conservative: only peels sentences ending
    in `.`, `?`, `!` followed by whitespace. Leaves trailing partial sentence
    in remainder for the next call.
    """
    out: list[str] = []
    while True:
        m = _SENT_BOUND.match(buf)
        if not m:
            break
        out.append(m.group(1).strip())
        buf = buf[m.end():]
    return out, buf


class ClaudeSession:
    """Long-lived `claude --print --input-format=stream-json` subprocess.

    Cold start happens once at __init__; each turn() call writes a JSON message
    to stdin and reads stream events off stdout. Drops per-turn latency from
    ~7s (per-turn CLI cold start) to ~2.5s (just the API call).
    """

    def __init__(self, *, session_id: str, system_prompt: str, model: str | None):
        cmd = [
            "claude", "--print",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--include-partial-messages",
            "--verbose",
            "--session-id", session_id,
            "--system-prompt", system_prompt,
        ]
        if model:
            cmd += ["--model", model]
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )

    def alive(self) -> bool:
        return self.proc.poll() is None

    def close(self):
        if self.proc.stdin and not self.proc.stdin.closed:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
        try:
            self.proc.terminate()
            self.proc.wait(timeout=5)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass

    def turn(self, user_msg: str, *, on_sentence, on_first_token=None) -> str:
        if not self.alive():
            raise RuntimeError("claude subprocess died")
        assert self.proc.stdin and self.proc.stdout
        msg = {"type": "user", "message": {"role": "user", "content": user_msg}}
        try:
            self.proc.stdin.write(_json.dumps(msg) + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError) as e:
            raise RuntimeError(f"claude subprocess broken: {e}")

        full: list[str] = []
        buf = ""
        saw_first = False

        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                evt = _json.loads(line)
            except _json.JSONDecodeError:
                continue
            etype = evt.get("type")
            if etype == "stream_event":
                ev = evt.get("event", {})
                if ev.get("type") == "content_block_delta":
                    delta = ev.get("delta", {})
                    if delta.get("type") == "text_delta":
                        text = delta.get("text", "")
                        if text:
                            if not saw_first:
                                saw_first = True
                                if on_first_token:
                                    on_first_token()
                            full.append(text)
                            buf += text
                            sentences, buf = _peel_sentences(buf)
                            for s in sentences:
                                on_sentence(s)
            elif etype == "result":
                # Turn complete — flush trailing partial sentence and return
                if buf.strip():
                    on_sentence(buf.strip())
                return "".join(full).strip()
            elif etype == "error":
                msg = evt.get("error") or evt.get("message") or "unknown"
                return f"[claude error: {msg}]"

        # Stream closed unexpectedly
        if buf.strip():
            on_sentence(buf.strip())
        return "".join(full).strip()


def stream_with_tts(
    user_msg: str,
    *,
    session: "ClaudeSession",
    say_voice: str,
    kokoro_python: Path | None,
    kokoro_voice: str,
    edge_bin: Path | None,
    edge_voice: str,
    piper_bin: Path | None,
    piper_voice: Path | None,
    backend: str,
    do_tts: bool,
) -> tuple[str, int, int]:
    """Run Claude streaming + TTS pipeline through a persistent session.

    The session amortizes the ~7s CLI cold start across the whole rehearsal,
    so each turn pays only the API roundtrip (~2s).

    Returns (full_text, ttft_ms, total_ms).
    """
    sentence_q: _queue.Queue[str | None] = _queue.Queue()
    t_start = time.monotonic()
    ttft_ms = -1

    def tts_worker():
        while True:
            s = sentence_q.get()
            if s is None:
                return
            if not do_tts:
                continue
            speak(
                s,
                say_voice=say_voice,
                kokoro_python=kokoro_python,
                kokoro_voice=kokoro_voice,
                edge_bin=edge_bin,
                edge_voice=edge_voice,
                piper_bin=piper_bin,
                piper_voice=piper_voice,
                backend=backend,
            )

    worker = _threading.Thread(target=tts_worker, daemon=True)
    worker.start()

    def on_sentence(s: str):
        # Print as it arrives so terminal shows progress before audio finishes
        print(f"  \033[1;36m›\033[0m {s}", flush=True)
        sentence_q.put(s)

    def on_first():
        nonlocal ttft_ms
        ttft_ms = int((time.monotonic() - t_start) * 1000)

    full = session.turn(
        user_msg,
        on_sentence=on_sentence,
        on_first_token=on_first,
    )
    sentence_q.put(None)
    worker.join(timeout=180)
    total_ms = int((time.monotonic() - t_start) * 1000)
    return full, ttft_ms, total_ms


def find_bin(name: str, candidates: list[Path]) -> Path | None:
    found = shutil.which(name)
    if found:
        return Path(found)
    for cand in candidates:
        if cand.exists():
            return cand
    return None


def find_edge_tts() -> Path | None:
    return find_bin("edge-tts", EDGE_TTS_BIN_CANDIDATES)


def find_piper() -> Path | None:
    return find_bin("piper", PIPER_BIN_CANDIDATES)


def find_kokoro() -> Path | None:
    """Return the venv python path if the kokoro setup is intact, else None."""
    if KOKORO_VENV_PYTHON.exists() and KOKORO_MODEL.exists() and KOKORO_VOICES.exists():
        return KOKORO_VENV_PYTHON
    return None


KOKORO_RUNNER = r"""
import os, sys, soundfile as sf
from kokoro_onnx import Kokoro
model_path, voices_path, voice, out_path = sys.argv[1:5]
text = sys.stdin.read()
m = Kokoro(model_path, voices_path)
samples, sr = m.create(text, voice=voice, speed=1.0, lang="en-us")
sf.write(out_path, samples, sr)
"""


def speak_kokoro(text: str, voice: str, venv_python: Path) -> bool:
    """Synthesize via kokoro (in its venv subprocess), play via afplay."""
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        wav_path = tmp.name
    try:
        gen = subprocess.run(
            [
                str(venv_python),
                "-c", KOKORO_RUNNER,
                str(KOKORO_MODEL),
                str(KOKORO_VOICES),
                voice,
                wav_path,
            ],
            input=text,
            text=True,
            capture_output=True,
            timeout=60,
        )
        if gen.returncode != 0 or not Path(wav_path).exists() or os.path.getsize(wav_path) < 100:
            return False
        subprocess.run(["afplay", wav_path], check=False)
        return True
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    finally:
        try:
            os.unlink(wav_path)
        except OSError:
            pass


def speak_edge_tts(text: str, voice: str, edge_bin: Path) -> bool:
    """Synthesize via edge-tts, play via afplay. Returns True on success."""
    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
        mp3_path = tmp.name
    try:
        gen = subprocess.run(
            [str(edge_bin), "--voice", voice, "--text", text,
             "--write-media", mp3_path],
            capture_output=True,
            text=True,
            timeout=45,
        )
        if gen.returncode != 0 or not Path(mp3_path).exists() or os.path.getsize(mp3_path) < 100:
            return False
        subprocess.run(["afplay", mp3_path], check=False)
        return True
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    finally:
        try:
            os.unlink(mp3_path)
        except OSError:
            pass


def speak_piper(text: str, voice_model: Path, piper_bin: Path) -> bool:
    """Synthesize via piper, play via afplay. Returns True on success."""
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        wav_path = tmp.name
    try:
        gen = subprocess.run(
            [str(piper_bin), "-m", str(voice_model), "-f", wav_path],
            input=text,
            text=True,
            capture_output=True,
            timeout=60,
        )
        if gen.returncode != 0 or not Path(wav_path).exists():
            return False
        # afplay blocks until playback completes — that's what we want for an
        # interview rehearsal so the user listens fully before replying.
        subprocess.run(["afplay", wav_path], check=False)
        return True
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    finally:
        try:
            os.unlink(wav_path)
        except OSError:
            pass


def speak(text: str, *, say_voice: str,
          kokoro_python: Path | None, kokoro_voice: str,
          edge_bin: Path | None, edge_voice: str,
          piper_bin: Path | None, piper_voice: Path | None,
          backend: str) -> None:
    """Strip markdown noise, then speak via the chosen backend (or cascade)."""
    if not text:
        return
    cleaned = re.sub(r"[`*_#>]", "", text)
    cleaned = re.sub(r"\[(.*?)\]\((.*?)\)", r"\1", cleaned)  # markdown links → text
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return

    # backend ∈ {"auto", "kokoro", "edge", "piper", "say"}
    try_kokoro = backend in ("auto", "kokoro") and kokoro_python is not None
    try_edge = backend in ("auto", "edge") and edge_bin is not None
    try_piper = backend in ("auto", "piper") and piper_bin is not None and piper_voice and piper_voice.exists()

    if try_kokoro:
        if speak_kokoro(cleaned, kokoro_voice, kokoro_python):
            return
    if try_edge:
        if speak_edge_tts(cleaned, edge_voice, edge_bin):
            return
    if try_piper:
        if speak_piper(cleaned, piper_voice, piper_bin):
            return

    try:
        subprocess.run(
            ["say", "-v", say_voice], input=cleaned, text=True, check=False
        )
    except FileNotFoundError:
        pass


def _write_meta(path: Path, data: dict) -> None:
    """Atomically write session metadata as JSON."""
    import json as _j
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(_j.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)


def _update_meta(path: Path, **changes) -> None:
    import json as _j
    if path.exists():
        try:
            data = _j.loads(path.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    else:
        data = {}
    data.update(changes)
    _write_meta(path, data)


def run_electron_mode(args) -> int:
    """Headless mode for the Electron app. JSON commands in, JSON events out.

    Stdin: line-delimited JSON commands:
      {"cmd":"start_recording"}
      {"cmd":"stop_recording"}
      {"cmd":"feedback"}
      {"cmd":"quit"}

    Stdout: line-delimited JSON events:
      {"event":"state","state":"idle|recording|transcribing|thinking|speaking|debriefing|done"}
      {"event":"transcript","text":"..."}      # what whisper heard
      {"event":"sentence","text":"..."}        # one Interviewer sentence ready to TTS
      {"event":"timing","ttft_ms":...,"total_ms":...}
      {"event":"feedback","text":"..."}        # coach output
      {"event":"system","text":"..."}          # neutral status messages
      {"event":"log","text":"..."}             # debug
      {"event":"error","message":"..."}
    """
    import json as _j
    import threading as _t

    def emit(evt):
        try:
            sys.stdout.write(_j.dumps(evt) + "\n")
            sys.stdout.flush()
        except Exception:
            pass

    def log(msg):
        emit({"event": "log", "text": str(msg)})

    sys_path, coach_path = resolve_prompts(args.mode)
    if not sys_path.exists():
        emit({"event": "error", "message": f"missing system prompt for mode '{args.mode}': {sys_path}"})
        return 2
    system_prompt = sys_path.read_text(encoding="utf-8")
    coach_prompt = coach_path.read_text(encoding="utf-8") if coach_path.exists() else ""

    session_id = str(uuid.uuid4())
    session_dir = make_session_dir()
    log(f"session {session_dir.name} (mode={args.mode}, prompt={sys_path.name})")
    emit({"event": "system", "text": f"Mode: {args.mode}"})

    # Write session metadata so the Electron app can list and tag past sessions.
    meta_path = session_dir / "meta.json"
    started_at = dt.datetime.now().isoformat(timespec="seconds")
    _write_meta(meta_path, {
        "mode": args.mode,
        "started_at": started_at,
        "ended_at": None,
        "has_feedback": False,
        "session_id": session_id,
    })

    # TTS backend pick (kokoro preferred)
    kokoro_python = find_kokoro() if args.backend in ("auto", "kokoro") else None
    edge_bin = find_edge_tts() if args.backend in ("auto", "edge") else None
    piper_bin = find_piper() if args.backend in ("auto", "piper") else None

    def speak_now(text: str):
        speak(
            text,
            say_voice=args.voice,
            kokoro_python=kokoro_python,
            kokoro_voice=args.kokoro_voice,
            edge_bin=edge_bin,
            edge_voice=args.edge_voice,
            piper_bin=piper_bin,
            piper_voice=args.piper_voice,
            backend=args.backend,
        )

    # Boot the persistent claude session
    emit({"event": "state", "state": "init"})
    log("warming up claude (cold start ~10s)...")
    try:
        claude_session = ClaudeSession(
            session_id=session_id,
            system_prompt=system_prompt,
            model=args.model,
        )
    except Exception as e:
        emit({"event": "error", "message": f"failed to spawn claude: {e}"})
        return 2

    # Lazy-load whisper/sounddevice/webrtcvad — first call downloads model
    try:
        import listener  # type: ignore
        # Pre-warm whisper now so first transcription doesn't lag
        log("loading whisper...")
        listener._load_whisper()
        log("whisper ready")
    except Exception as e:
        emit({"event": "error", "message": f"voice-in unavailable: {e}"})
        return 2

    import sounddevice as _sd
    import numpy as _np

    # Streaming-with-TTS helper that emits events for the renderer
    def reply_streamed(user_msg: str, *, kind: str = "user_turn"):
        import queue as _q
        import time as _time
        sentence_q: _q.Queue[str | None] = _q.Queue()
        t0 = _time.monotonic()
        ttft_ms = -1
        emit({"event": "state", "state": "thinking"})

        def tts_worker():
            while True:
                s = sentence_q.get()
                if s is None:
                    return
                speak_now(s)

        worker = _t.Thread(target=tts_worker, daemon=True)
        worker.start()

        def on_sentence(s):
            emit({"event": "sentence", "text": s})
            sentence_q.put(s)

        def on_first():
            nonlocal ttft_ms
            ttft_ms = int((_time.monotonic() - t0) * 1000)
            emit({"event": "state", "state": "speaking"})

        try:
            full = claude_session.turn(
                user_msg, on_sentence=on_sentence, on_first_token=on_first,
            )
        except Exception as e:
            sentence_q.put(None)
            emit({"event": "error", "message": f"claude turn failed: {e}"})
            emit({"event": "state", "state": "idle"})
            return ""

        sentence_q.put(None)
        worker.join(timeout=300)
        total_ms = int((_time.monotonic() - t0) * 1000)
        emit({"event": "timing", "ttft_ms": ttft_ms, "total_ms": total_ms})
        append_transcript(session_dir, "Interviewer", full)
        return full

    # Trigger the opener so the user hears Interviewer speak first.
    emit({"event": "system", "text": "Interviewer will start now."})
    reply_streamed("Begin the interview now with your standard opener.", kind="opener")
    emit({"event": "state", "state": "idle"})

    # Recording state
    recording_frames: list[_np.ndarray] = []
    rec_stream = None
    rec_lock = _t.Lock()
    rec_active = False

    def on_audio(indata, frames, time_info, status):
        if status:
            log(f"audio status: {status}")
        with rec_lock:
            if rec_active:
                recording_frames.append(indata.copy())

    def start_recording():
        nonlocal rec_stream, rec_active
        with rec_lock:
            recording_frames.clear()
            rec_active = True
        rec_stream = _sd.InputStream(
            samplerate=listener.SAMPLE_RATE,
            channels=1,
            dtype="float32",
            blocksize=listener.FRAME_SAMPLES,
            callback=on_audio,
        )
        rec_stream.start()
        emit({"event": "state", "state": "recording"})

    def stop_recording_and_process():
        nonlocal rec_stream, rec_active
        with rec_lock:
            rec_active = False
        if rec_stream is not None:
            try:
                rec_stream.stop()
                rec_stream.close()
            except Exception:
                pass
            rec_stream = None
        emit({"event": "state", "state": "transcribing"})

        if not recording_frames:
            emit({"event": "system", "text": "No audio captured."})
            emit({"event": "state", "state": "idle"})
            return

        audio = _np.concatenate(recording_frames, axis=0).flatten()
        try:
            transcript = listener._transcribe(audio)
        except Exception as e:
            emit({"event": "error", "message": f"whisper failed: {e}"})
            emit({"event": "state", "state": "idle"})
            return

        if not transcript.strip():
            emit({"event": "system", "text": "Whisper heard nothing — try again."})
            emit({"event": "state", "state": "idle"})
            return

        emit({"event": "transcript", "text": transcript})
        append_transcript(session_dir, "Candidate", transcript)

        # Voice command short-circuits
        norm = re.sub(r"[^a-z0-9 ]+", "", transcript.lower()).strip()
        norm = re.sub(r"\s+", " ", norm)
        if any(p in norm for p in ("quit", "end interview", "end the interview",
                                  "im done", "i'm done", "wrap it up")):
            run_debrief()
            return
        if any(p in norm for p in ("coach me", "give me feedback", "feedback now",
                                   "feedback please", "how did i do")):
            run_live_feedback()
            emit({"event": "state", "state": "idle"})
            return

        reply_streamed(transcript)
        emit({"event": "state", "state": "idle"})

    def run_live_feedback():
        if not coach_prompt:
            emit({"event": "system", "text": "Coach prompt missing."})
            return
        emit({"event": "state", "state": "debriefing"})
        try:
            fb = call_coach(
                session_dir / "transcript.md", coach_prompt, scope="live",
                model=args.coach_model,
            )
        except Exception as e:
            emit({"event": "error", "message": f"coach failed: {e}"})
            return
        emit({"event": "feedback", "text": fb})
        with open(session_dir / "live-feedback.md", "a", encoding="utf-8") as fh:
            fh.write(f"## {dt.datetime.now().isoformat(timespec='seconds')}\n\n")
            fh.write(fb + "\n\n---\n\n")

    def run_debrief():
        emit({"event": "state", "state": "debriefing"})
        had_feedback = False
        if coach_prompt:
            try:
                debrief = call_coach(
                    session_dir / "transcript.md", coach_prompt, scope="full",
                    model=args.coach_model,
                )
                feedback_path = session_dir / "feedback.md"
                feedback_path.write_text(debrief + "\n", encoding="utf-8")
                emit({"event": "feedback", "text": debrief})
                emit({"event": "system",
                      "text": f"Debrief saved to {feedback_path}"})
                had_feedback = True
            except Exception as e:
                emit({"event": "error", "message": f"debrief failed: {e}"})
        # Stamp the session as ended in meta.json so the Electron viewer can
        # tag completed vs incomplete rehearsals.
        _update_meta(
            meta_path,
            ended_at=dt.datetime.now().isoformat(timespec="seconds"),
            has_feedback=had_feedback,
        )
        emit({"event": "state", "state": "done"})

    # Command loop
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                cmd = _j.loads(line).get("cmd", "")
            except _j.JSONDecodeError:
                continue
            if cmd == "start_recording":
                start_recording()
            elif cmd == "stop_recording":
                stop_recording_and_process()
            elif cmd == "feedback":
                run_live_feedback()
                emit({"event": "state", "state": "idle"})
            elif cmd == "quit":
                # Stop any active recording first
                with rec_lock:
                    rec_active = False
                if rec_stream is not None:
                    try:
                        rec_stream.stop()
                        rec_stream.close()
                    except Exception:
                        pass
                run_debrief()
                break
    finally:
        try:
            claude_session.close()
        except Exception:
            pass

    return 0


def make_session_dir() -> Path:
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    path = SESSIONS_DIR / stamp
    path.mkdir(exist_ok=True)
    return path


def append_transcript(path: Path, who: str, text: str) -> None:
    with open(path / "transcript.md", "a", encoding="utf-8") as fh:
        fh.write(f"### {who} — {dt.datetime.now().isoformat(timespec='seconds')}\n\n")
        fh.write(text.strip() + "\n\n")


def call_coach(transcript_path: Path, coach_prompt: str, *, scope: str,
               model: str | None = None) -> str:
    """Side-call to a fresh claude session for feedback (separate from Interviewer)."""
    if not transcript_path.exists():
        return "[no transcript yet — nothing to debrief]"
    transcript = transcript_path.read_text(encoding="utf-8")
    if not transcript.strip():
        return "[transcript empty]"
    framing = (
        "Mode: live mid-session feedback on the most recent exchange only."
        if scope == "live"
        else "Mode: full end-of-session debrief on the entire transcript below."
    )
    prompt = f"{framing}\n\nTranscript:\n\n{transcript}"
    cmd = [
        "claude", "--print",
        "--system-prompt", coach_prompt,
        "--no-session-persistence",
    ]
    if model:
        cmd += ["--model", model]
    try:
        result = subprocess.run(
            cmd,
            input=prompt,
            capture_output=True,
            text=True,
            timeout=180,
            encoding="utf-8",
        )
    except subprocess.TimeoutExpired:
        return "[coach timed out]"
    if result.returncode != 0:
        return f"[coach exited {result.returncode}: {(result.stderr or '').strip()[:300]}]"
    return (result.stdout or "").strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--kokoro-voice",
        default=DEFAULT_KOKORO_VOICE,
        help=f"kokoro voice (default: {DEFAULT_KOKORO_VOICE}). 54 available; "
        "try am_adam, am_michael, am_eric, bm_george, bm_lewis, af_heart, af_bella.",
    )
    parser.add_argument(
        "--edge-voice",
        default=DEFAULT_EDGE_VOICE,
        help=f"edge-tts voice (used as fallback; default: {DEFAULT_EDGE_VOICE})",
    )
    parser.add_argument(
        "--voice",
        default="Samantha",
        help="macOS `say` voice (used only when --backend=say or as last fallback)",
    )
    parser.add_argument(
        "--piper-voice",
        type=Path,
        default=DEFAULT_PIPER_VOICE,
        help=f"Piper voice .onnx model path (default: {DEFAULT_PIPER_VOICE})",
    )
    parser.add_argument(
        "--backend",
        choices=["auto", "kokoro", "edge", "piper", "say"],
        default="auto",
        help="TTS backend: auto (cascade kokoro→edge→piper→say, default), or pin one.",
    )
    parser.add_argument(
        "--say",
        action="store_true",
        help="Shortcut for --backend=say (force macOS `say`)",
    )
    parser.add_argument("--no-tts", action="store_true", help="Disable TTS — text-only")
    parser.add_argument(
        "--text-only",
        action="store_true",
        help="Disable TTS and accept typed input only (no dictation hint)",
    )
    parser.add_argument(
        "--no-debrief",
        action="store_true",
        help="Skip the end-of-session coach debrief prompt",
    )
    parser.add_argument(
        "--model",
        default="claude-haiku-4-5",
        help="Claude model for the interviewer (default: claude-haiku-4-5 — fast). "
        "Override with claude-sonnet-4-6 or claude-opus-4-7 for richer probes at higher latency.",
    )
    parser.add_argument(
        "--coach-model",
        default="claude-sonnet-4-6",
        help="Claude model for coach feedback (default: sonnet — better grading; "
        "haiku gives a thinner debrief).",
    )
    parser.add_argument(
        "--silence-ms",
        type=int,
        default=1500,
        help="Milliseconds of silence that ends your turn (default: 1500). "
        "Bump to 2000 if the bot keeps cutting you off mid-thought; drop to 900 "
        "for snappier turn-taking once you trust the VAD.",
    )
    parser.add_argument(
        "--no-stream",
        action="store_true",
        help="Disable streaming TTS (wait for full Claude response before speaking). "
        "Default is streaming, which cuts perceived latency by ~50%%.",
    )
    parser.add_argument(
        "--electron",
        action="store_true",
        help="Electron-app mode: read JSON commands from stdin, emit JSON events "
        "to stdout. Push-to-talk recording (no VAD auto-end). For use behind "
        "the bundled Electron UI; stdout is NOT human-readable.",
    )
    parser.add_argument(
        "--mode",
        choices=["cv", "full", "deck", "culture"],
        default="full",
        help="Rehearsal mode. Picks the matching prompts/system-MODE.md and "
        "prompts/coach-MODE.md. CV = drill metric claims. Full = end-to-end mock. "
        "Deck = walkthrough + Socratic probes. Culture = values/motivation Qs.",
    )
    parser.add_argument(
        "--mic",
        action="store_true",
        help="Voice-in mode: mic + VAD + whisper STT. You speak, system detects end-of-speech, pipes to interviewer-bot.",
    )
    parser.add_argument(
        "--ptt",
        action="store_true",
        help="Push-to-talk: hit Enter to start recording, Enter again to stop. Implies --mic.",
    )
    args = parser.parse_args(argv)
    if args.text_only:
        args.no_tts = True
    if args.say:
        args.backend = "say"
    if args.ptt:
        args.mic = True
    if args.electron:
        # Electron mode is its own beast — uses push-to-talk via JSON commands,
        # not VAD. Mic and TTS are always on.
        args.mic = False  # we manage mic ourselves
        args.no_tts = False
        return run_electron_mode(args)

    voice_in = None
    if args.mic:
        voice_in = _load_listener()
        if voice_in is None:
            print(yellow("  [falling back to keyboard input]"))
            args.mic = False
            args.ptt = False

    kokoro_python = find_kokoro() if args.backend in ("auto", "kokoro") else None
    edge_bin = find_edge_tts() if args.backend in ("auto", "edge") else None
    piper_bin = find_piper() if args.backend in ("auto", "piper") else None

    if args.no_tts:
        voice_label = "muted"
    elif args.backend == "say":
        voice_label = f"say {args.voice}"
    elif args.backend == "kokoro" or (args.backend == "auto" and kokoro_python is not None):
        voice_label = f"kokoro {args.kokoro_voice}"
    elif args.backend == "edge" or (args.backend == "auto" and edge_bin is not None):
        voice_label = f"edge-tts {args.edge_voice}"
    elif args.backend == "piper" or piper_bin is not None:
        voice_label = f"piper {args.piper_voice.stem}"
    else:
        voice_label = f"say {args.voice}"

    if not SYSTEM_PROMPT_PATH.exists():
        print(f"missing {SYSTEM_PROMPT_PATH}", file=sys.stderr)
        return 2
    system_prompt = SYSTEM_PROMPT_PATH.read_text(encoding="utf-8")
    coach_prompt = (
        COACH_PROMPT_PATH.read_text(encoding="utf-8")
        if COACH_PROMPT_PATH.exists() else ""
    )

    session_id = str(uuid.uuid4())
    session_dir = make_session_dir()

    print(banner(f"  Interview-coach — session {session_dir.name}"))
    print(f"  voice: {voice_label}")
    print(f"  session id: {session_id}")
    if args.ptt:
        input_mode = "push-to-talk (Enter to start/stop recording)"
    elif args.mic:
        input_mode = "voice (speak naturally; ~1.5s of silence ends your turn)"
    else:
        input_mode = "keyboard"
    print(f"  input: {input_mode}")
    print(f"  transcript: {session_dir / 'transcript.md'}")
    if args.mic:
        print(
            "\n  Voice commands while in mic mode:\n"
            "    say \"coach me\" / \"give me feedback\"  → live grade on last exchange\n"
            "    say \"switch to keyboard\"             → fall back to typing\n"
            "    say \"quit\" / \"end interview\"          → exit + run debrief\n"
        )
    else:
        print(
            "  /coach mid-session for live feedback;  /mic to switch to voice;\n"
            "  'quit' to exit and run the debrief.\n"
        )

    if not args.text_only and not args.mic:
        print(
            yellow(
                "  Tip: tap fn-fn (or your dictation key) to dictate. "
                "Hit return when the line looks right.\n"
            )
        )

    first_turn = True

    # Persistent Claude subprocess (the latency fix).
    # Cold start once at startup → every turn after costs ~2s API roundtrip
    # instead of ~7s of CLI overhead per turn.
    claude_session: "ClaudeSession | None" = None
    # Persistent session is used whenever we'd otherwise stream — TTS is
    # orthogonal. We pay cold start once at startup and every turn after
    # is a fast API roundtrip.
    use_session = not args.no_stream
    if use_session:
        print(yellow("  [warming up Interviewer — boots once, ~5s, then turns are fast]"))
        try:
            claude_session = ClaudeSession(
                session_id=session_id,
                system_prompt=system_prompt,
                model=args.model,
            )
        except Exception as e:
            print(yellow(f"  [persistent session failed: {e} — falling back to per-turn calls]"))
            claude_session = None
            use_session = False

    # Bot speaks first — pays the cold-start latency during the opener
    # (which the user listens to anyway), not after their first answer.
    # This makes the conversation feel naturally interviewer-led and absorbs
    # the unavoidable ~9s first-turn latency into bot speech time.
    if claude_session is not None and args.mic:
        print(f"\n{banner('Interviewer>')}", end="", flush=True)
        try:
            opener_text, opener_ttft, opener_total = stream_with_tts(
                "Begin the interview now with your standard opener.",
                session=claude_session,
                say_voice=args.voice,
                kokoro_python=kokoro_python,
                kokoro_voice=args.kokoro_voice,
                edge_bin=edge_bin,
                edge_voice=args.edge_voice,
                piper_bin=piper_bin,
                piper_voice=args.piper_voice,
                backend=args.backend,
                do_tts=True,
            )
            first_turn = False
            print(f"  \033[2m[opener ttft {opener_ttft}ms · total {opener_total}ms — every turn after this is much faster]\033[0m", flush=True)
            append_transcript(session_dir, "Interviewer", opener_text)
        except Exception as e:
            print(yellow(f"\n  [opener failed: {e} — proceeding to user input]"))

    def is_voice_command(text: str, *phrases: str) -> bool:
        norm = re.sub(r"[^a-z0-9 ]+", "", text.lower()).strip()
        norm = re.sub(r"\s+", " ", norm)
        return any(p in norm for p in phrases)

    while True:
        try:
            if args.mic and voice_in is not None:
                print(green("You> ") + "[listening...]", flush=True)
                if args.ptt:
                    user_input = voice_in.record_push_to_talk()
                else:
                    user_input = voice_in.listen_and_transcribe(
                        end_silence_ms=args.silence_ms,
                    )
                user_input = (user_input or "").strip()
                if not user_input:
                    # Pure voice mode: silently re-listen instead of touching keyboard
                    print(yellow("  [no speech — relistening]"), flush=True)
                    continue
                print(f"{green('You>')} {user_input}")

                # Voice command detection — bypass claude entirely on these
                if is_voice_command(user_input,
                                    "quit", "end interview", "wrap it up",
                                    "im done", "i'm done", "end the interview",
                                    "stop the interview"):
                    print(yellow("  [voice command: quit]"))
                    break
                if is_voice_command(user_input,
                                    "coach me", "grade me",
                                    "give me feedback", "give me some feedback",
                                    "feedback now", "feedback please",
                                    "want feedback", "need feedback",
                                    "how did i do", "live coach"):
                    if not coach_prompt:
                        print(yellow("  [coach prompt missing — skipping]"))
                        continue
                    print(yellow("  [coach reading the last exchange — ~10s...]"))
                    feedback = call_coach(
                        session_dir / "transcript.md", coach_prompt, scope="live",
                        model=args.coach_model,
                    )
                    print(f"\n\033[1;35m── Coach ──\033[0m\n{feedback}\n")
                    with open(session_dir / "live-feedback.md", "a", encoding="utf-8") as fh:
                        fh.write(f"## {dt.datetime.now().isoformat(timespec='seconds')}\n\n")
                        fh.write(feedback + "\n\n---\n\n")
                    speak(
                        "Coach feedback printed. Continuing the interview when you're ready.",
                        say_voice=args.voice,
                        kokoro_python=kokoro_python,
                        kokoro_voice=args.kokoro_voice,
                        edge_bin=edge_bin,
                        edge_voice=args.edge_voice,
                        piper_bin=piper_bin,
                        piper_voice=args.piper_voice,
                        backend=args.backend,
                    )
                    continue
                if is_voice_command(user_input,
                                    "switch to keyboard", "use keyboard",
                                    "type instead"):
                    print(yellow("  [voice command: switch to keyboard]"))
                    args.mic = False
                    args.ptt = False
                    continue
            else:
                user_input = input(green("You> ")).strip()
        except (EOFError, KeyboardInterrupt):
            print("\n[interrupted]")
            break

        if user_input.lower() in {"/text", "/keyboard"}:
            print(yellow("  [switching to keyboard input]"))
            args.mic = False
            args.ptt = False
            continue
        if user_input.lower() in {"/mic", "/voice"}:
            if voice_in is None:
                voice_in = _load_listener()
            if voice_in is not None:
                args.mic = True
                print(yellow("  [switching to voice input]"))
            continue

        if not user_input:
            continue
        if user_input.lower() in {"quit", "exit", ":q"}:
            break

        if user_input.lower() in {"/coach", "/feedback", "/grade"}:
            if not coach_prompt:
                print(yellow("  [coach prompt missing — skipping]"))
                continue
            print(yellow("  [coach reading the last exchange — ~10s...]"))
            feedback = call_coach(
                session_dir / "transcript.md", coach_prompt, scope="live"
            )
            print(f"\n\033[1;35m── Coach ──\033[0m\n{feedback}\n")
            with open(session_dir / "live-feedback.md", "a", encoding="utf-8") as fh:
                fh.write(f"## {dt.datetime.now().isoformat(timespec='seconds')}\n\n")
                fh.write(feedback + "\n\n---\n\n")
            continue

        append_transcript(session_dir, "Candidate", user_input)

        # On the first turn, prepend the system prompt by feeding it as the
        # first message — this is a workaround if --system-prompt is large
        # enough to risk arg-list truncation. claude CLI handles long
        # --system-prompt fine in practice but stdin-piped input is safer.
        # For now the --system-prompt flag works.
        if args.no_stream:
            # Legacy path: wait for full reply, then TTS the whole thing
            t_claude = time.monotonic()
            reply = call_claude(
                user_input,
                session_id=session_id,
                first_turn=first_turn,
                system_prompt=system_prompt,
                model=args.model,
            )
            claude_ms = int((time.monotonic() - t_claude) * 1000)
            first_turn = False

            wrapped = "\n".join(textwrap.wrap(reply, width=92, replace_whitespace=False))
            print(f"\n{banner('Interviewer>')}{wrapped}\n")
            print(f"  \033[2m[claude {claude_ms}ms total]\033[0m", flush=True)
            append_transcript(session_dir, "Interviewer", reply)

            if not args.no_tts:
                speak(
                    reply,
                    say_voice=args.voice,
                    kokoro_python=kokoro_python,
                    kokoro_voice=args.kokoro_voice,
                    edge_bin=edge_bin,
                    edge_voice=args.edge_voice,
                    piper_bin=piper_bin,
                    piper_voice=args.piper_voice,
                    backend=args.backend,
                )
        else:
            # Streaming path: speak sentences as they arrive
            print(f"\n{banner('Interviewer>')}", end="", flush=True)
            # If the persistent session died (rare), restart it transparently
            if claude_session is None or not claude_session.alive():
                print(yellow("  [restarting Interviewer subprocess...]"))
                if claude_session is not None:
                    try: claude_session.close()
                    except Exception: pass
                claude_session = ClaudeSession(
                    session_id=session_id,
                    system_prompt=system_prompt,
                    model=args.model,
                )
            reply, ttft_ms, total_ms = stream_with_tts(
                user_input,
                session=claude_session,
                say_voice=args.voice,
                kokoro_python=kokoro_python,
                kokoro_voice=args.kokoro_voice,
                edge_bin=edge_bin,
                edge_voice=args.edge_voice,
                piper_bin=piper_bin,
                piper_voice=args.piper_voice,
                backend=args.backend,
                do_tts=not args.no_tts,
            )
            first_turn = False
            print(f"  \033[2m[ttft {ttft_ms}ms · total {total_ms}ms]\033[0m", flush=True)
            append_transcript(session_dir, "Interviewer", reply)

    # Tear down the persistent claude subprocess
    if claude_session is not None:
        try:
            claude_session.close()
        except Exception:
            pass

    transcript_path = session_dir / "transcript.md"
    print(f"\nTranscript saved to {transcript_path}")

    # End-of-session debrief.
    # In voice mode: run automatically (no keyboard prompt — the user already
    # said "quit" or equivalent). In keyboard mode: ask for confirmation.
    has_content = (
        transcript_path.exists()
        and len(transcript_path.read_text(encoding="utf-8").strip()) > 0
    )
    if has_content and coach_prompt and not args.no_debrief:
        if args.mic:
            run_debrief = True
        else:
            try:
                answer = input(
                    green("\nRun the coach debrief on this session? [Y/n] ")
                ).strip().lower()
            except (EOFError, KeyboardInterrupt):
                answer = ""
            run_debrief = answer in {"", "y", "yes"}
        if run_debrief:
            print(yellow("\n  [coach reading the full transcript — ~30s...]"))
            debrief = call_coach(transcript_path, coach_prompt, scope="full",
                                 model=args.coach_model)
            feedback_path = session_dir / "feedback.md"
            feedback_path.write_text(debrief + "\n", encoding="utf-8")
            print(f"\n\033[1;35m── Debrief ──\033[0m\n{debrief}\n")
            print(f"Saved to {feedback_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
