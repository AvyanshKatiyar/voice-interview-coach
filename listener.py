"""Microphone listener with VAD + whisper STT.

Records from the default input device, segments by webrtcvad voice-activity,
and returns a transcript via faster-whisper. Designed to feel like natural
turn-taking — you stop talking, ~1.5 seconds of silence later, the system
moves on.

Push-to-talk fallback (`record_push_to_talk`) is the safety net if VAD
misbehaves on a quiet mic or noisy room.
"""
from __future__ import annotations

import array
import collections
import os
import queue
import sys
import threading
import time
from pathlib import Path

import numpy as np
import sounddevice as sd
import webrtcvad
from faster_whisper import WhisperModel

# Whisper model — base.en is the sweet spot for tech-vocab interview speech.
# CTranslate2 INT8 weights ≈ 74 MB; first call downloads, then cached at
# ~/.cache/huggingface/hub/.
WHISPER_MODEL_NAME = "Systran/faster-whisper-base.en"
WHISPER_COMPUTE = "int8"  # CPU-friendly; "int8_float16" if Metal works

# Audio config — webrtcvad ONLY accepts 8/16/32/48 kHz with 10/20/30 ms frames.
SAMPLE_RATE = 16000
FRAME_MS = 30
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 480 samples
FRAME_BYTES = FRAME_SAMPLES * 2  # int16

# End-of-speech tuning — overridable per-call via listen_and_transcribe(end_silence_ms=…)
START_VOICED_MS = 300       # at least 300ms of voiced frames before "speech started"
DEFAULT_END_SILENCE_MS = 1500  # was 800; bumped because users without headphones get clipped on natural pauses
PRE_ROLL_MS = 300           # keep this much pre-speech audio so the first phoneme isn't clipped
MAX_UTTERANCE_MS = 60_000   # 60s hard cap per turn

VAD_AGGRESSIVENESS = 2      # 0=permissive .. 3=very aggressive
SILENCE_RMS_FALLBACK = 200  # if VAD is unsure, fall back to RMS threshold

_whisper_model: WhisperModel | None = None


def _load_whisper() -> WhisperModel:
    """Lazy-load whisper. First call downloads the model (~74 MB)."""
    global _whisper_model
    if _whisper_model is None:
        # Print to stderr so we don't pollute the JSON protocol stdout used
        # by the Electron app.
        print("  [loading whisper base.en — first run downloads ~74 MB...]",
              flush=True, file=sys.stderr)
        _whisper_model = WhisperModel(WHISPER_MODEL_NAME, compute_type=WHISPER_COMPUTE)
    return _whisper_model


def _frames_to_pcm(frames: list[bytes]) -> np.ndarray:
    """Concat int16 frames → float32 numpy in [-1, 1]."""
    pcm_bytes = b"".join(frames)
    pcm = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
    return pcm


def _transcribe(pcm_float: np.ndarray) -> str:
    if pcm_float.size < SAMPLE_RATE // 2:  # under 0.5s — likely cough/glitch
        return ""
    model = _load_whisper()
    segments, _info = model.transcribe(
        pcm_float,
        language="en",
        beam_size=5,
        vad_filter=False,  # already segmented by webrtcvad
        condition_on_previous_text=False,
    )
    return " ".join(seg.text.strip() for seg in segments).strip()


def listen_and_transcribe(
    *,
    on_audio_start=None,
    debug: bool = False,
    end_silence_ms: int = DEFAULT_END_SILENCE_MS,
) -> str:
    """Open mic, wait for speech, stop on silence, transcribe.

    Returns the transcript (possibly empty). Caller decides what to do with
    empty transcripts (probably: re-prompt or beep).
    """
    vad = webrtcvad.Vad(VAD_AGGRESSIVENESS)
    audio_q: queue.Queue[bytes] = queue.Queue()

    def callback(indata, frames, time_info, status):
        if status and debug:
            print(f"  [audio status: {status}]", file=sys.stderr)
        # indata is float32; convert to int16 bytes for VAD + storage
        int16 = (indata[:, 0] * 32767).astype(np.int16).tobytes()
        audio_q.put(int16)

    # Pre-roll buffer so we don't clip the first word
    pre_roll_frames = max(1, PRE_ROLL_MS // FRAME_MS)
    pre_roll: collections.deque[bytes] = collections.deque(maxlen=pre_roll_frames)

    speech_frames: list[bytes] = []
    voiced_ms = 0
    silence_ms = 0
    speech_started = False
    started_at: float | None = None

    with sd.InputStream(
        samplerate=SAMPLE_RATE,
        channels=1,
        dtype="float32",
        blocksize=FRAME_SAMPLES,
        callback=callback,
    ):
        if on_audio_start:
            on_audio_start()

        leftover = b""
        while True:
            try:
                chunk = audio_q.get(timeout=0.5)
            except queue.Empty:
                continue
            data = leftover + chunk
            # Slice exact 30ms frames for VAD
            for i in range(0, len(data) - FRAME_BYTES + 1, FRAME_BYTES):
                frame = data[i : i + FRAME_BYTES]
                try:
                    is_voiced = vad.is_speech(frame, SAMPLE_RATE)
                except Exception:
                    is_voiced = False
                if not speech_started:
                    pre_roll.append(frame)
                    if is_voiced:
                        voiced_ms += FRAME_MS
                        if voiced_ms >= START_VOICED_MS:
                            # Speech started; carry pre-roll into the buffer
                            speech_started = True
                            started_at = time.monotonic()
                            speech_frames.extend(pre_roll)
                            silence_ms = 0
                            if debug:
                                print("  [speech started]", file=sys.stderr)
                    else:
                        voiced_ms = max(0, voiced_ms - FRAME_MS // 2)
                else:
                    speech_frames.append(frame)
                    if is_voiced:
                        silence_ms = 0
                    else:
                        silence_ms += FRAME_MS
                    if silence_ms >= end_silence_ms:
                        if debug:
                            print(f"  [end of speech: {len(speech_frames) * FRAME_MS}ms]", file=sys.stderr)
                        leftover = b""
                        return _transcribe(_frames_to_pcm(speech_frames))
                    if started_at and (time.monotonic() - started_at) * 1000 > MAX_UTTERANCE_MS:
                        return _transcribe(_frames_to_pcm(speech_frames))
            leftover = data[(len(data) // FRAME_BYTES) * FRAME_BYTES :]


def record_push_to_talk(*, debug: bool = False) -> str:
    """Press Enter to start, Enter again to stop. Reliable fallback for VAD failure."""
    input("  [hit Enter to START recording]")
    print("  [recording... hit Enter to STOP]", flush=True)

    audio_q: queue.Queue[bytes] = queue.Queue()
    stop_flag = threading.Event()

    def callback(indata, frames, time_info, status):
        int16 = (indata[:, 0] * 32767).astype(np.int16).tobytes()
        audio_q.put(int16)

    def waiter():
        sys.stdin.readline()
        stop_flag.set()

    threading.Thread(target=waiter, daemon=True).start()

    frames: list[bytes] = []
    with sd.InputStream(
        samplerate=SAMPLE_RATE,
        channels=1,
        dtype="float32",
        blocksize=FRAME_SAMPLES,
        callback=callback,
    ):
        while not stop_flag.is_set():
            try:
                frames.append(audio_q.get(timeout=0.2))
            except queue.Empty:
                pass

    return _transcribe(_frames_to_pcm(frames))


if __name__ == "__main__":
    # Standalone smoke test:
    #   python listener.py            → VAD mode
    #   python listener.py --ptt      → push-to-talk
    mode = "vad"
    if "--ptt" in sys.argv:
        mode = "ptt"
    if "--debug" in sys.argv:
        debug = True
    else:
        debug = False
    print(f"listener smoke test — mode: {mode}")
    print("speak now (or press Enter for ptt)...")
    if mode == "ptt":
        out = record_push_to_talk(debug=debug)
    else:
        out = listen_and_transcribe(
            on_audio_start=lambda: print("  [listening...]", flush=True),
            debug=debug,
        )
    print(f"\nTranscript: {out!r}")
