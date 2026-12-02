# Feature: Voice recognition (adults-only checks)

- Status: `in-progress` (live from 2026-12-02; measured offline on household clips, live pass rate not yet measured)
- Last updated: 2026-12-02
- Plan: none; requested directly after the face check refused Eduardo (2026-12-02). Builds on
  [face recognition](face-recognition.md).

## Overview

Some requests are only for Eduardo and Adriana: WhatsApp calls ([whatsapp-calls.md](whatsapp-calls.md)), and
changes, stories and answers to Claude ([claude-code.md](claude-code.md)). They used to need the camera to see
one of them. Now the voice of the last thing said is checked first, entirely on this computer, so a parent can
ask from across the room; the camera remains the fallback. Voice OR face passes.

Out of scope: identifying kids or guests, crediting memories to a speaker, resisting a replayed recording (the
threat is the kids asking, not an attacker), and enrolling by voice command.

## User-facing behavior

- A parent asks ("Reachy, call grandma", "tell Claude…"): if their voice matches, the request goes ahead at once.
  If not (too short, a kid, someone else, Reachy's own voice), the camera looks as before (up to 8 s, or someone
  recognized in the last 30 s). Refused requests say "…if that's you, look at me and ask again".
- A parent and the kids talking over each other counts as the parent: a clip of Adriana with the kids audible
  scored 0.59.
- Enabled when `VOICE_RECOGNITION_ENABLED` (default `1`) and someone is enrolled; otherwise nothing changes.

## Current architecture

```mermaid
flowchart LR
  Mic[microphone frames] -->|HybridRuntime.handle_frame, not while the intercom is open| Tap[VoiceIdentity.feed]
  Tap --> Ring[(last 15 s, memory only, Reachy's own speech marked)]
  Gate[allowed_person_in_front] -->|who_spoke| Check[last utterance and its last 2 s]
  Ring --> Check
  Check --> Model[WeSpeaker ResNet34 ONNX: 256-d voiceprint]
  Model --> Prints[(voices/voices.json)]
  Gate -->|no voice match| Face[camera look, as before]
```

- `feed` keeps each frame (resampled to 16 kHz) with its time, marking it as Reachy's own when his speaker was
  playing (`LocalStream.playback_until`) or within 0.3 s after, for the echo.
- `who_spoke` takes the last 10 s, drops Reachy's speech, finds speech by loudness (30 ms frames, 10 dB over the
  quietest fifth, pauses under 0.6 s joined) and keeps the last utterance, at most 6 s. Under 1 s: no check.
  It embeds the utterance and, when longer, its last 2 s; a person's score is the lower of the two cosine
  similarities to their voiceprint. The best enrolled person passes if their score is at least 0.40 and they
  are allowed. Every check is logged with all scores ("Voice check: recognized Eduardo (Eduardo 0.52, Adriana
  0.11; 3.2 s of speech)").
- Features are Kaldi-compatible 80-bin log-mel filterbanks computed in numpy (matched `kaldi-native-fbank` to
  1e-4), mean-normalized per utterance, as WeSpeaker was trained.

### Why these numbers (2026-12-02)

Eduardo labelled 220 clips cut from two weeks of conversation records (Reachy's mic): 26 Eduardo, 38 Adriana,
49 kids, 9 other adults, 41 Reachy/TV/noise, 57 mixed. Each adult's voiceprint was learned from other days' clips
and tested on the held-out day. At 0.40 the adults passed 88% and no clip of only kids or other adults did (the
highest scored 0.35). Replaying the recordings through `VoiceIdentity` showed a kid talking straight after
Eduardo's request merging into one utterance and passing as him (2026-11-26); requiring the last 2 s to match too
blocked it. Final replay: adults 83% (53/64), kids and other adults 0/57. The live voiceprints are the mean of all
labelled clips per adult. Wake-word recordings (mostly made on the Mac in September) were useless as enrolment.

## Canonical files and contracts

| Area | File or interface | Responsibility / contract |
|------|-------------------|---------------------------|
| Recognition | `src/reachy_mini_conversation_app/voice_identity.py` | `VoiceIdentity(voices_path, embedder=, clock=)`: `feed(frame)`, `who_spoke(allowed) -> VoiceMatch \| None` (blocking, ~100 ms), `start()` (loads the model in the background), `own_voice_until`, `enrolled`. `fbank`, `load_embedder`, `load_voices`, `save_voices`, `voices_path_for`. |
| Model | `Wespeaker/wespeaker-voxceleb-resnet34-LM`, `voxceleb_resnet34_LM.onnx`, pinned revision `f0c48c29…` | CC-BY-4.0, ~26 MB, downloaded once to the Hugging Face cache; one onnxruntime thread. |
| Voiceprints | `<memory dir>/voices/voices.json` | `{version: 1, model: "wespeaker-voxceleb-resnet34-LM", people: [{person_id, name, clips, embedding[256]}]}`; folder 0700, file 0600, atomic writes. Another `model` is ignored. |
| Gate | `whatsapp_calls.allowed_person_in_front(..., voice=)` / `parent_in_front` | Voice first, then the camera. Used by `tools/call_person.py`, `tools/claude_code.py`, `quick_commands.py` (`_parent_in_front`) and `claude_code.answer_handler`. |
| Microphone tap | `HybridRuntime.set_voice_tap` | Every frame from `handle_frame`, after the intercom check (the intercom's room audio goes only to the phone). |
| Wiring | `main.py` `_build_voice_identity` | Built when enabled and enrolled; needs the hybrid runtime; `ToolDependencies.voice_identity`. |
| Config | `VOICE_RECOGNITION_ENABLED` | Default `1`. |

### Enrolling

From 16 kHz mono 16-bit WAV clips of one person alone, a few seconds each, through Reachy's mic:

```sh
.venv/bin/python -m reachy_mini_conversation_app.voice_identity \
  ~/.local/share/reachy_mini_conversation_app/voices/voices.json Adriana clip1.wav clip2.wav …
```

This replaces that person's voiceprint and keeps the others. Restart the app to load it.

## Extension guide

### Safe to extend

- Re-enroll with more or newer clips (the kids' voices change; the adults' less so).
- Add voice to another adults-only check by passing `voice=deps.voice_identity` to `allowed_person_in_front`.

### Do not change without updating this document and its tests

- `MATCH_THRESHOLD` (0.40) and `TAIL_S` (2 s): both were measured; re-run the held-out test before moving them.
- The memory-only buffer: room audio must never be written or sent anywhere by this feature.

## Constraints, privacy, and failure modes

- Room audio stays in memory (last 15 s) and never leaves this computer; only the voiceprints are stored.
- A replayed recording of a parent passes. Accepted: the risk is the kids, who would also need to know to do it.
- A parent talking while the kids do counts as the parent.
- Model load failure or an error during a check: logged, the voice passes nobody, the camera still can.
- Short answers ("sí", one word) are under 1 s and go to the camera.

## Dependencies

`onnxruntime` and `huggingface-hub` (already installed through `reachy-mini` and the app). No torch.

## Testing

### Unit tests

| File | Covers |
|------|--------|
| `tests/test_voice_identity.py` | A parent who just spoke passes; a kid, an enrolled-but-not-allowed voice, Reachy's own voice, under 1 s of speech and old speech do not; a kid talking straight after a parent is refused (fails without the 2 s tail check); only the last utterance is checked; 24 kHz frames resampled; nothing written; voiceprints 0600/0700 and round trip; another model's voiceprints ignored; model failure refuses; fbank shape; the gate passes a heard parent without the camera, falls back to the camera, refuses a kid, works without face recognition. |
| `tests/test_hybrid_runtime.py` | `test_voice_recognition_hears_the_room_but_not_the_intercom` |
| `tests/test_whatsapp_calls.py`, `tests/tools/test_call_person.py`, `tests/test_claude_code.py`, `tests/test_quick_commands.py` | The gates, unchanged behaviour without a voice service. |

### Test commands

```sh
.venv/bin/python -m pytest tests/test_voice_identity.py tests/test_whatsapp_calls.py tests/tools/test_call_person.py tests/test_claude_code.py tests/test_quick_commands.py -q
```

2026-12-02: all passed; the full suite passed before deploying.

## Changelog

| Date | Change |
|------|--------|
| 2026-12-02 | Built and deployed: voice OR face at the adults-only checks, 0.40 with the last-2-s check, voiceprints from 64 labelled clips. |
