# voice-interview-coach — how it works

A self-contained local CLI that runs a mock interview against a custom
interviewer persona, then grades your performance. Powered entirely by the
Claude Code CLI — no API tokens, no paid third-party services.

This is the architecture rundown. For getting-started instructions see
`README.md`.

## What you actually do

```bash
cd ~/voice-interview-coach
./run.sh
```

You see a `You>` prompt. Type your answer (or hit `fn fn` to dictate). Hit
return.

The interviewer-bot responds in text on screen and through your speakers
via a neural voice (kokoro `am_michael` by default).

Type `quit` when you're done. The bot offers an automatic debrief that
grades your performance with quoted lines, soft-spot diagnosis, and the
single highest-leverage tweak before your real interview.

## Three runtime modes

### 1. The rehearsal loop (default)

Stay in role. Reply to the interviewer's questions. They probe specific
numbers on your CV and pull on weak threads in your submitted materials.
Session memory persists across turns via a Claude session UUID — the
interviewer remembers what they asked you 5 minutes ago.

### 2. Live coach interrupt — type `/coach`

Mid-session, when you want a snap grade on the most recent exchange:

```
You> /coach
  [coach reading the last exchange — ~10s...]

── Coach ──
[concrete, quoted-line feedback on what just happened]
```

The coach is a **separate Claude session** (different system prompt, no
context of being the interviewer). It reads your transcript file and grades
cold. Then control returns to the interviewer-bot — you keep going.

Live feedback gets appended to `sessions/<timestamp>/live-feedback.md`.

### 3. End-of-session debrief — automatic on `quit`

When you exit, the coach reads the full transcript and produces a
structured debrief, scored on the axes defined in `coach-prompt.md`. Saved
to `sessions/<timestamp>/feedback.md`.

## The two prompts that drive everything

### `system-prompt.md` — the interviewer role

A template you fill in. Contains:
- The interviewer's persona, role, company, published POV
- Their interview structure (phases, openers, what to probe in each)
- The candidate's CV (every metric claim, with the high-risk ones flagged)
- The submitted take-home materials (deck / case / writeup)
- Any hidden gaps the interviewer should probe if the candidate doesn't
  surface them first
- Final tonal notes (compare to a known interviewer style)

Edit it to dial difficulty up or down. To make the bot more adversarial,
append: *"Pull on every weak number twice. Don't accept first answers."*

### `coach-prompt.md` — the post-mortem voice

Different role: a PM-interview coach reviewing the rehearsal. Knows the
target role and the published POV, but grades cold from the transcript.
Three scoring axes (you define them — defaults: specificity, defensibility
under follow-up, tone fit).

Rules: must quote actual lines (no paraphrasing), no generic advice, every
tweak references a specific exchange.

## The architecture

```
You (mic / keyboard)
   │
   ▼
coach.py main loop
   │
   ├─→ /coach? ─→ Subprocess: claude --print --system-prompt <coach-prompt>
   │              with the transcript piped in
   │              → prints feedback, doesn't speak
   │
   └─→ otherwise ─→ Subprocess: claude --print
                    First turn: --session-id <uuid> --system-prompt <interviewer role>
                    Later turns: --resume <uuid>  (interviewer remembers state)
                    │
                    ▼
                    stdout text
                    │
                    ├─→ terminal (color-formatted)
                    ├─→ TTS cascade: kokoro → edge-tts → piper → say
                    │   (first one that succeeds wins; afplay drains the audio)
                    │
                    └─→ sessions/<ts>/transcript.md (append)

quit → optional debrief: claude --print --system-prompt <coach-prompt>
       with full transcript → sessions/<ts>/feedback.md
```

Two Claude sessions on disk per rehearsal: the interviewer UUID (persistent
across the loop) and one-off coach calls (no persistence). The coach never
sees the interviewer role and vice versa.

## TTS cascade — why four backends

1. **kokoro** (local, ~310MB neural model) — best quality, runs on Apple
   Silicon CPU at ~1.6s per sentence. No network needed.
2. **edge-tts** (online, Microsoft Edge endpoint) — kicks in if kokoro is
   missing. Free, no auth, but needs internet.
3. **piper-tts** (local, ~63MB) — kicks in if both above fail. More
   robotic but fully offline.
4. **macOS `say`** — last resort. Always works.

Pin a specific backend with `--backend kokoro|edge|piper|say` if you want
to stop the auto-cascade.

## File layout

```
voice-interview-coach/
├── coach.py              # main loop + TTS cascade + coach side-call
├── listener.py           # whisper STT + VAD (used in --mic / --ptt modes)
├── coach-prompt.md       # the post-mortem coach role
├── system-prompt.md      # the interviewer role + CV + take-home context
├── README.md             # quick reference / getting started
├── RUNDOWN.md            # this file
├── run.sh                # launcher (sets PATH, drops into coach.py)
├── setup.sh              # idempotent fresh-Mac bootstrap
├── prompts/              # per-mode prompt pairs (cv, deck, culture, full)
├── electron-app/         # native macOS desktop launcher (optional)
└── sessions/             # one dir per rehearsal (gitignored)
    └── 20260511-2030/
        ├── transcript.md     # full back-and-forth, timestamped
        ├── live-feedback.md  # any /coach interrupts during the session
        └── feedback.md       # the end-of-session debrief
```

## How to use it for an actual rehearsal

1. **First, fill in the prompt files.** `system-prompt.md` is a template
   with placeholders — replace every `[bracketed]` field with your
   interviewer's role, your CV bullets, and your take-home deck. Same for
   `coach-prompt.md` (scoring axes, output format).
2. **First run — 20 minutes, uninterrupted.** Don't break out of role; if
   you draw a blank, say *"let me think for a beat"* in voice. Read the
   debrief slowly afterward.
3. **Drill the weakest claim, then re-run.** The transcript file is the
   honest signal: any number the bot had to clarify twice is a number to
   drill before the real interview.

## Extending it

- **Different target company:** clone the repo, edit `system-prompt.md`
  and `coach-prompt.md`.
- **Multiple modes (CV-only / deck-only / culture-only):** use the
  per-mode files in `prompts/`. The Electron app exposes mode selection
  in its UI; CLI users can extend `coach.py`'s `resolve_prompts()` to
  accept `--mode <name>`.
- **Different STT backend:** the `input()` call in the main loop is the
  integration point. Drop in a `whisper.cpp` subprocess that listens until
  silence and returns text.
- **Add a third role (HR screener, tech interviewer, exec):** add a new
  prompt pair and another mode.

## What this is not

- Not a substitute for the substantive prep your role-specific framework
  asks for. This tool is the rehearsal harness, not the framework.
- Not a real interviewer. The bot drills cadence and number recall well;
  it cannot predict every actual probe a human will throw.
- Not deterministic. Same prompt twice produces different probes. That's
  the feature, not a bug.
