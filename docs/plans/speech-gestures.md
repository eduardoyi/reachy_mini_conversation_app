# Plan: Speech gestures

- Status: `in-progress`
- Last updated: 2026-12-02
- Feature doc: [docs/features/speech-gestures.md](../features/speech-gestures.md)

## Goal

Reachy moves with what he says, as upstream's "Reachy mini comes alive" release does (pollen-robotics/
reachy_mini_conversation_app#614, model `HuggingFaceM4/reachy-gestures`). Then, if it can be made reliable, he also
reacts to what people say.

## Scope and assumptions

- Port, not merge: this fork is 343 commits off upstream and runs Gemini Live, while #614 is wired into the Hugging
  Face backend.
- Gestures on what Reachy says, at upstream's default `when_sure` level; negative gestures kept (Eduardo).
- Not during stories, games, the intercom, sleep, or when a tool moves the head.
- On by default (`GESTURES_ENABLED=1`), so the deploy enables it without editing the live `.env`.
- Dependency review: the model and tokenizer are Apache-2.0 Hugging Face repos at pinned revisions, downloaded once;
  inference is local, no data leaves the mini. `sentencepiece` is already installed via `wake-benchmark`.

## Offline check before building (2026-12-02)

The real model over 15 days of conversation records (2026-11-18 to 12-02, 338 conversations, 715 sentences Reachy
said, 553 turns people said), scored in under 5 s:

| Kind | `when_necessary` (0.8) | `when_sure` (0.4) | `when_unsure` (0.05) | Negative at `when_sure` |
|------|------|------|------|------|
| Reachy says | 38% | 47% | 52% | 12 of 335 |
| People say (react) | 5% | 7% | 11% | 13 of 39 |

Reachy's Spanish lines got sensible picks (welcoming for greetings, grateful for "De nada", calming for "No te
preocupes, Enzo", helpful for story offers). A few negative picks read wrong ("No te alcancé a escuchar bien" →
irritated); Eduardo chose to keep them. Reactions to people were a third negative, often on mis-transcribed speech
(Korean or German text from Spanish kids) or kids playing ("No puedo. No puedo." → downcast). 128 of 187
non-game conversations would get at least one gesture; Gemini called `play_emotion` 20 times in all 338.

## Implementation order

1. [x] Shared `emotions_library()`; play_emotion and the thinking cue use it.
2. [x] `gestures.py`: `GestureLibrary`, `GestureMove`, `SpeechGestures` (sentence cutting and audio timing for
   Gemini's streamed pieces).
3. [x] `MovementManager.play_gesture` / `cancel_gesture`, only on a free head, ignored asleep.
4. [x] Gemini hooks: audio, transcript, reply end, turn end, tool calls, interruptions, shutdown; paused during games.
5. [x] Config, `.env.example`, README, feature doc, tests.
6. [ ] Full suite (done: 3667 passed, 4 skipped), deploy, watch the live log ("Gesture … starts in", "Gesture skipped").
7. [x] Reactions to what people say: why they misfired (below), fixed with two rules and an answer-first guard.
8. [x] Deploy reactions (2026-12-02 23:59, `d7daa12`). [ ] Check "Reaction …" log lines against the records.

## Why reactions misfired (2026-12-02)

The first read ("a third of reactions negative") overstated it. Read with what was said before and after, 27 of the
39 `when_sure` reactions fit: greetings, "Gracias", "risas", "Qué linda", calming for "me está gritando", fear while a
kid tells a dragon story. The 12 that did not:

- Mishearings (7): Gemini's input transcript in a language nobody spoke (Korean twice, "Bitch", "emergência",
  "preocupação", "merci", "Bye, Dr. Phil."). Mostly single words or a foreign script.
- Literal readings (2): "Bueno, yo el lunes ya no trabajo" → downcast (good news), "¿Qué? No es nada valgo…" → loving.
- Not said to Reachy (1): "Aimar, ese pie el pie no" → fear.
- Odd but harmless (2): loving for "Bye.", grateful for "de nada."

Two rules, skip a foreign script and require 3 words for a negative reaction, take it to 35 reactions with 8 judged
wrong, only 2 of them noticeable (the "lunes" and "Aimar" ones). Timing could not be measured offline (the records
keep when a turn's first piece arrived, not its last), so a reaction plays only before Reachy's answer starts; the
"Reaction …" log lines will show how often it gets in.

## Acceptance criteria

- Gestures play during ordinary conversations and none during games, stories, sleep or head-moving tools.
- No audio glitches when the model loads; no movement-loop stalls.
- Log lines show leads near zero or positive (gestures with their sentences, not after).

## Risks

- Timing is estimated from characters per second; long replies may drift. Mitigated by placing each sentence against
  the audio received with it.
- A gesture already playing finishes during a barge-in (≤ 3 s of motor noise near the microphones).
- `sentencepiece` lives in the `wake-benchmark` group; a deploy without that group leaves gestures off.

## Test strategy

Unit tests with a fake model and clock (`tests/test_gestures.py`), movement-manager command tests, Gemini message
tests, and a real-model smoke run on the mini. Live check by log after deploy.

## Progress log

- 2026-12-02: Offline check above. Eduardo approved: build, keep negative gestures, deploy and enable, then look
  into reactions. Built and tested; real model 0.42 s load, ~3 ms a sentence, Italian works too. Full suite 3667
  passed, 4 skipped. Deployed 23:48 (`a3d00ff`); app back up with no errors.
- 2026-12-02: Reactions analysed (above) and built behind `GESTURES_REACT_ENABLED` (default on); deployed 23:59 (`d7daa12`), app back up with no errors.
