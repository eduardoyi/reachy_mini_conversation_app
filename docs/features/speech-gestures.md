# Feature: Speech gestures

- Status: `in-progress`
- Last updated: 2026-12-02
- Plan: [docs/plans/speech-gestures.md](../plans/speech-gestures.md)

## Overview

Reachy plays a short recorded gesture that matches the sentence he is saying: a welcome for "¡Hola, Enzo!", a calming
move for "No te preocupes", downcast for "Perdón, me confundí", success for "¡Vamos!". Gemini can play emotions
through `play_emotion`, but rarely does (20 calls in 338 conversations, 2026-11-18 to 12-02), so he mostly just
talked.

A small classifier picks the gesture: [`HuggingFaceM4/reachy-gestures`](https://huggingface.co/HuggingFaceM4/reachy-gestures),
a multilingual MiniLM that Pollen and Hugging Face fine-tuned to choose one of the recorded emotions for a sentence,
or none. It runs locally on the CPU in about 3 ms a sentence. The code is ported from the upstream conversation app
(pollen-robotics/reachy_mini_conversation_app#614, `622a3a6`) and fitted to Gemini Live.

Reachy also reacts to what people say, right when their turn is in and before he answers (the model's second output,
`GESTURES_REACT_ENABLED`). Out of scope: the upstream settings-page controls, and upstream's "every sentence" level that fills plain sentences with calm moves.

## User-facing behavior

- While Reachy speaks in a Gemini conversation, each finished sentence the model is sure enough about (probability
  at least 0.4 at the default `when_sure` level) gets its gesture, timed to when that sentence plays.
- One gesture at a time: a sentence that starts while the last gesture still plays gets none. Gestures last at most
  3 s; a longer recording slows to a stop over its last half second.
- Negative gestures (downcast, irritated, fear…) are kept on purpose (Eduardo, 2026-12-02).
- Reactions: when Gemini's transcript of the person's turn is finished (or, failing that, when the answer's first
  audio arrives), the turn gets one reaction gesture, played at once. None once Reachy has started answering or a
  gesture still plays, none for a transcript in a script nobody at home speaks (Korean, Cyrillic…: a mishearing), and
  no negative reaction (`NEGATIVE_GESTURES`) to fewer than 3 words. A reaction can take the place of the answer's
  first-sentence gesture (one gesture at a time).
- A gesture never waits behind or interrupts another move: if a dance, an emotion Gemini asked for, a speaker turn,
  a photo aim, holding still for head touches, following the phone, listening or sleep owns the head, the gesture
  is dropped.
- When Gemini calls a tool that moves the head (`MOVING_TOOLS`: dance, play_emotion, move_head, sweep_look,
  head_tracking, camera, take_photo, magazine_cover, go_to_sleep, turn_off, play_game), gestures waiting to play are
  dropped and the rest of that turn gets none. Other tools (lights, weather…) leave gestures on.
- Interrupted (Gemini's or the local barge-in), gestures waiting to play and the unfinished sentence are dropped.
  A gesture already playing finishes (≤ 3 s) rather than freezing the head mid-motion.
- Games and stories run outside the Gemini conversation; as a safety net, nothing gestures while the game host is
  active. The intercom closes the cloud conversation, so it gets none either.
- The model loads once per app run, half a second after the first reply has finished playing (loading holds Python's
  lock for a moment, ~0.4 s on the Mac mini). Until then, and if it cannot load, Reachy just talks as before.
- Disabled (`GESTURES_ENABLED=0`): nothing loads and nothing gestures.

## Current architecture

```mermaid
flowchart LR
  G[Gemini Live server message] -->|audio chunk| A[SpeechGestures.audio: when the queued voice ends]
  G -->|output transcription piece| S[SpeechGestures.said: cut sentences, place each in the audio]
  S --> M[GestureLibrary.match: MiniLM + say head]
  M -->|GestureMove, call_later at its start| MM[MovementManager.play_gesture]
  MM -->|only if the head is free| Q[move queue]
```

Gemini sends Reachy's voice and its transcript in small pieces, faster than real time. `SpeechGestures` keeps the
time the audio received so far will finish playing (`audio`). A transcript piece arrives with, or just after, its
audio, so a sentence starting in a piece is placed its length (at 14 characters a second) before that time. When a
sentence ends (`.`, `!`, `?` or `…` followed by a space or the end of the text so far, or the end of the reply), the
model matches it and the gesture is scheduled with `loop.call_later` for when the sentence plays. A sentence whose
audio has already played gets none. The handler feeds the sentence after the message's audio, so it is placed
against the audio it came with.

`MovementManager.play_gesture` runs on the movement thread: it appends the gesture to the move queue only when
nothing but breathing plays or waits, and records it so `cancel_gesture` removes only that gesture if it has not
started. `GestureMove` is an `EmotionQueueMove`, so it plays toward the speaker and on top of the head-tracking
anchor like any emotion.

## Canonical files and contracts

| Area | File or interface | Responsibility / contract |
|------|-------------------|---------------------------|
| Model and timing | `src/reachy_mini_conversation_app/gestures.py` | `GestureLibrary` (model, pinned revisions, `match`/`pick`), `GestureMove` (3 s cap, slowdown), `SpeechGestures` (sentence cutting and timing), `MOVING_TOOLS`, `LEVEL_THRESHOLDS`, `load_library_in_background` (once per process) |
| Gemini hooks | `src/reachy_mini_conversation_app/gemini_live.py` | `audio` per voice chunk, `said` per output transcription piece, `reply_finished` on `generation_complete`, `turn_complete`, `tool_call` per function call, `cancel` in `_clear_playback_for_interrupt`, `stop_background_work` and shutdown; `_game_running` pauses |
| Movement | `src/reachy_mini_conversation_app/moves.py` | `play_gesture` / `cancel_gesture` commands; ignored while asleep |
| Shared emotions | `src/reachy_mini_conversation_app/dance_emotion_moves.py` | `emotions_library()`: one `RecordedMoves` for play_emotion, the thinking cue and gestures |
| Config | `config.py`, `.env.example`, README | `GESTURES_ENABLED` (default `1`), `GESTURES_REACT_ENABLED` (default `1`), `GESTURES_LEVEL` (`when_necessary` 0.8, `when_sure` 0.4, `when_unsure` 0.05) |

Dependencies: `onnxruntime` (already required by `reachy-mini`) and `sentencepiece` (installed through the
`wake-benchmark` group, which the Mac mini deploy syncs). `sentencepiece` was not added to the main dependencies
because `uv lock` on the mini cannot build `pycairo`'s metadata (no `pkg-config`); add it from the laptop. Without
it, the model does not load and gestures stay off with a "Gestures unavailable" warning.

## Extension guide

### Safe to extend

- `MOVING_TOOLS`: add a new tool that moves the head.
- `LEVEL_THRESHOLDS` / `GESTURES_LEVEL`: tune how lively Reachy is.
- Another provider (GPT Live, Hugging Face): create a `SpeechGestures` and call the same six methods.

### Do not change without updating this document and its tests

- Gestures never delay or interrupt other moves, and a playing gesture is never cut mid-motion.
- Sentences and transcripts are never logged: the log lines have the move, its probability, the sentence length (or
  the turn's word count) and the lead time only.
- The model revision and tokenizer revision stay pinned.

## Constraints, privacy, and failure modes

- Everything runs locally; no text leaves the Mac mini for gestures. The model and the emotions dataset download
  from Hugging Face once into the cache.
- Memory: the quantized model is about 118 MB.
- Timing is an estimate (characters per second); "Gesture … starts in +x.xx s" log lines show the lead for tuning.
- Load or match failures log a warning and leave Reachy talking without gestures.

## Test inventory

| Test | What it covers |
|------|----------------|
| `tests/test_gestures.py` | reactions (once per turn, before the answer only, foreign script and short negative turns skipped, switch), sentence cutting and placement, one at a time, end of reply, movement-manager hand-off, interruption, moving tools, off/paused/unloaded (and loading after the reply), late text, 3 s cap and slowdown, thresholds per level |
| `tests/test_moves.py` (`-k gesture`) | only on a free head (breathing allowed; other moves, listening, holding still, photo, phone look block), cancel drops only a queued gesture, ignored asleep |
| `tests/test_gemini_live.py` (`-k gesture`) | Gemini messages reach the timing (audio, transcript, tool call, reply end, turn end, interruption); paused during games |
| `tests/tools/test_play_emotion.py` | play_emotion and the thinking cue on the shared emotions library |

Commands run on 2026-12-02 (Mac mini): `.venv/bin/python -m pytest tests/test_gestures.py tests/test_moves.py
tests/test_gemini_live.py tests/tools/test_play_emotion.py`, ruff, mypy on the changed modules, and the real model on
six Spanish and Italian lines (0.42 s load, 2.4–3.7 ms a sentence). Full suite: 3667 passed, 4 skipped (5 min 33 s).
