# voice-interview-coach

A voice-driven mock-interview rehearsal tool. You define an interviewer
persona in markdown; the tool plays that persona via a real voice loop —
speak, get probed, respond, get probed again, get debriefed at the end.

Powered entirely by the Claude Code CLI. No API tokens, no separate
credentials — if you have Claude Code installed, you have what you need.

The repo ships as a **template**: prompt files in `prompts/` and the
root-level `system-prompt.md` / `coach-prompt.md` are scaffolds you fill in
with your target interviewer's role, your CV, your take-home materials,
and the scoring axes you care about.

## Quick start

```bash
git clone <this-repo> ~/voice-interview-coach
cd ~/voice-interview-coach
./setup.sh              # one-time: creates .venv, installs voice deps
```

Fill in the prompt files (see "Customizing for your interview" below), then:

```bash
./run.sh --mic          # voice in + voice out — recommended
./run.sh --ptt          # push-to-talk if your mic is noisy
./run.sh                # keyboard input + voice out
./run.sh --no-tts       # silent, text-only
```

## Voice mode flow (`--mic`)

1. Bot speaks the first question. You hear it.
2. Mic auto-opens after the bot finishes. Speak naturally.
3. About 1.5 seconds of silence ends your turn → whisper transcribes → bot
   responds.
4. Loop. If no speech is detected, mic silently re-listens.
5. End by **saying** *"quit"* / *"end the interview"* / *"I'm done"* /
   *"wrap it up."*
6. Debrief runs automatically when you exit by voice.

**Pro tip:** wear headphones. Otherwise the bot's voice leaks into your mic
and gets transcribed as if you said it.

### Voice commands (recognized in any natural phrasing in `--mic` mode)

| Say… | Effect |
|---|---|
| *"quit"* / *"end the interview"* / *"I'm done"* | Exit and run the debrief |
| *"coach me"* / *"give me feedback"* / *"grade me"* | Pause the bot, run the live coach on the last exchange, resume |
| *"switch to keyboard"* / *"use keyboard"* | Drop out of voice mode mid-session |

### Keyboard-mode controls

When running without `--mic`: `/coach`, `/mic`, `/text`, `quit`.

## Modes

Four interviewer profiles ship as separate prompt pairs:

| Mode | Duration | Focus |
|---|---|---|
| `full` | ~25-30 min | Self-intro → take-home walkthrough → culture-fit |
| `cv` | ~10 min | CV claim drilling only |
| `deck` | ~12-18 min | Take-home deck walkthrough only |
| `culture` | ~10 min | Values/culture-fit questions only |

The Electron app launcher (see below) lets you pick a mode from a card UI.
For the CLI, edit `coach.py`'s default mode or pass `--mode <name>`.

## Customizing for your interview

Edit these files **before your first run**:

1. **`system-prompt.md`** (or `prompts/system-<mode>.md`) — defines the
   interviewer's role, persona, published POV, interview structure. Also
   contains the candidate's CV and submitted materials the interviewer is
   probing.
2. **`coach-prompt.md`** (or `prompts/coach-<mode>.md`) — defines how the
   post-interview debrief is scored and formatted.

Each file is currently a template with `[placeholder]` markers. Fill them
in. The `system-prompt.md` template documents the full structure expected
by the codebase.

## Electron app

A native macOS desktop app at `electron-app/` provides a card-based mode
picker, a live transcript view with TTS playback, and a session history
viewer with tabbed coach-feedback / transcript / live-notes panes.

```bash
cd electron-app
npm install
npm start
```

## Flags

| Flag | Effect |
|---|---|
| `--mic` | Voice input (whisper STT + VAD end-of-turn detection) |
| `--ptt` | Push-to-talk (Enter to start/stop recording) |
| `--no-tts` | Silent text output, no voice |
| `--text-only` | Same as `--no-tts` + suppresses dictation hint |
| `--say` | Force macOS `say` instead of kokoro |
| `--kokoro-voice <name>` | kokoro voice (default `am_michael`). 54 available. |
| `--edge-voice <name>` | edge-tts voice (default `en-IN-PrabhatNeural`) |
| `--backend <auto\|kokoro\|edge\|piper\|say>` | Pin TTS backend |
| `--voice <name>` | macOS `say` voice (only with `--say`) |
| `--piper-voice <path>.onnx` | Pin a specific piper voice model |

### Voice options worth trying

```bash
./run.sh --edge-voice en-IN-PrabhatNeural          # Indian male
./run.sh --edge-voice en-IN-NeerjaNeural           # Indian female
./run.sh --edge-voice en-US-JennyNeural            # US female
./run.sh --edge-voice en-US-GuyNeural              # US male, conversational
./run.sh --edge-voice en-GB-RyanNeural             # UK male
./run.sh --edge-voice en-GB-SoniaNeural            # UK female
```

Full catalog (~400 voices, ~70 languages): `edge-tts --list-voices | less`

### Swapping piper voices

Voice models live at `~/Library/Application Support/piper-voices/`. The
default is `en_US-amy-medium.onnx`. Browse alternates at
<https://huggingface.co/rhasspy/piper-voices/tree/main/en>.

## How it works

```
You type or speak
   │
   ▼
coach.py     ← reads system-prompt.md (interviewer persona + your context)
   │
   ▼
claude --print --bare --session-id <uuid>   (first turn)
claude --print --resume   <uuid>            (every later turn)
   │
   ▼
Stdout text → terminal
            → kokoro / edge-tts / piper / macOS `say` → speakers
            → sessions/<ts>/transcript.md
```

The Claude session stays alive across turns via the same `<uuid>` so the
interviewer-bot remembers what you've already discussed.

### TTS cascade (auto, no flags needed)

1. **kokoro** (local, ~1-2s per sentence on Apple Silicon). Best quality of
   the local options.
2. **edge-tts** (online Microsoft Edge endpoint, free, no auth) if kokoro
   missing/fails.
3. **piper-tts** (local, smaller model, more robotic) if both fail.
4. **macOS `say`** as last resort.

## Usage tips

- **Run a 20-min session, not a 60-min one.** The bot is most realistic
  when fresh. Quality degrades after ~30 turns because the conversation
  buffer gets dense.
- **Don't break character.** If you reply with *"hmm let me think about
  that,"* the bot may sit silent. Use *"Let me think for a beat"* in role,
  or `quit` and restart.
- **Read the transcript after each session.** The honest signal is in the
  gap between your answer and the bot's follow-up. If it had to clarify a
  number twice, that's a number to drill.

## Files

```
voice-interview-coach/
├── coach.py            # main loop
├── listener.py         # whisper STT + VAD (used in --mic / --ptt modes)
├── run.sh              # bash launcher
├── setup.sh            # one-time install (venv, kokoro, faster-whisper, etc.)
├── system-prompt.md    # CANONICAL interviewer template — fill this in
├── coach-prompt.md     # CANONICAL coach template — fill this in
├── prompts/            # per-mode prompt overrides
│   ├── system-full.md
│   ├── system-cv.md
│   ├── system-deck.md
│   ├── system-culture.md
│   ├── coach-full.md
│   ├── coach-cv.md
│   ├── coach-deck.md
│   └── coach-culture.md
├── electron-app/       # native macOS app (optional)
├── sessions/           # one dir per rehearsal (gitignored)
└── README.md
```

## License

MIT. See `LICENSE`.
