# Feature: Wake cue (antennas)

- Status: `in-progress`
- Last updated: 2026-11-15
- Plan: [Wake antenna cue](../plans/wake-antenna-cue.md)

## Overview

A visible "I heard you" signal, like the light on a smart speaker. On a wake the
antennas spring out to an alert V and hold it while Reachy listens; they ease
back once he starts answering. The head does a short chin-up lift at the same
time.

Before this, the only physical acknowledgment was a 0.18 s, 4° nod, and listening
froze the antennas wherever they happened to be, so a wake was easy to miss.

The antenna cue is independent of the [short WebRTC sound](hybrid-runtime.md#webrtc-wake-handover)
added on 2027-01-01. The sound waits until local commands have been ruled out.
Since 2026-10-28 every acoustic wake shows nothing until Whisper hears the name in the wake
audio (about 0.4 s, up to about 2 s); asleep, the name must come first (see
[hybrid runtime](hybrid-runtime.md)).

## User-facing behavior

- **Wake:** the antennas flick from wherever they are to ±35° (the spread of
  Pollen's `attentive` emotion), overshoot to about ±40° and settle in about
  0.35 s. The head lifts 8° and returns over 0.35 s.
- **Listening:** the antennas stay still in the alert pose while the user talks.
- **Thinking:** once the user stops, the antennas hold the alert pose and, after
  0.6 s, the head eases over 0.6 s into an 8° sideways tilt, looking 4° up, until
  he answers, the user talks again or the hold runs out; then it eases back over
  0.4 s. A quick answer shows nothing. With face tracking on, tracking pauses on
  the face meanwhile (it owns the head, so the tilt would not show) and the answer
  keeps that hold, as speaking does. The recorded `thoughtful` move Gemini Live
  queues 2 s into a silence plays on top of it.
  After a wake, "once the user stops" is when the local request clip closes
  (`start_thinking`), not when Gemini hears the request again from the queue:
  that came about 3 s later, under 1 s before the answer (2026-12-09).
- **No answer:** a Gemini Live turn that ends with no speech, no tool call and no
  interruption relaxes the antennas at once (`drop_attention`) and plays the
  recorded `uncertain` move, so a miss looks like "¿perdón?" rather than nothing.
- **Answering:** the first `set_speaking(True)` releases the pose; the antennas
  blend back to the current move's antennas over 0.4 s.
- **Follow-up turns:** in an open conversation, the user starting to talk
  (`set_listening(True)`) perks the antennas again, so each turn shows whose turn
  it is.
- **Timeout:** the pose relaxes 8 s after the wake or the user's last words,
  when the conversation closes, or when Reachy goes to sleep.
- **Waking from sleep:** the perk swings the antennas up from the folded sleep
  pose at no more than 6 rad/s. The 1.5 s rise to the neutral pose is the
  acknowledgement; there is no head lift after it. The lift started from the sleep
  pose captured at the wake, so it pulled the head back down after the rise and
  then up again (2026-10-28).

## Current architecture and target changes

The cue lives entirely in `MovementManager`'s antenna layer, the step that used
to apply the listening freeze. It does not queue a move, so it shows on the
first tick, even while a wake, gaze turn or other move is still running.

```mermaid
flowchart LR
  Wake[acknowledge_activation] --> Hold[_attentive_until = now + 8 s]
  Listen[set_listening True] --> Attentive
  Hold --> Attentive{attentive?}
  Attentive -- yes --> Perk[_perk_antennas: damped spring to ATTENTIVE_ANTENNAS, speed-capped]
  Attentive -- no --> Blend[blend back to move antennas over 0.4 s]
  Speak[set_speaking True] --> Release[_attentive_until = None]
  Close[set_conversation_active False / go_to_sleep / timeout] --> Release
```

Attentive means `_is_listening` or a live `_attentive_until` deadline. The
listening-end edge re-arms the deadline so the pose holds through the pause
before the answer, and sets `_thinking_since`; while attentive and not listening,
the head is tilted by `thinking_tilt(now - _thinking_since)` of `thinking_tilt_offset`,
in the head's own frame, after the antennas are computed (`_apply_thinking_tilt`).
Listening, speaking, `drop_attention` and the end of the hold clear it, and the tilt
eases out. With tracking on, the first tilted tick pauses it on the measured head with
the last sent tilt removed (`_pause_tracking_to_think`); `set_speaking(True)` keeps that
hold, otherwise tracking resumes once the tilt is out. The perk starts from the last commanded antennas, follows
`1 - exp(-t/0.1) cos(2π·3t)` toward the alert pose, and each tick's change is
clipped to `PERK_MAX_SPEED_RAD_S × dt`. While attentive, `_listening_antennas`
tracks the perk output so the release blend starts from where the antennas
actually are.

## Canonical files and contracts

| Area | File or interface | Responsibility / contract |
|------|-------------------|---------------------------|
| Constants | `moves.py`: `ATTENTIVE_ANTENNAS`, `ATTENTIVE_HOLD_S`, `PERK_DECAY_S`, `PERK_FREQUENCY_HZ`, `PERK_MAX_SPEED_RAD_S` | Alert pose (radians, `[left, right]`), hold timeout, spring shape and speed cap |
| Thinking tilt | `moves.py`: `thinking_tilt`, `thinking_tilt_offset`, `THINKING_*`, `MovementManager._apply_thinking_tilt` | Head tilt (8° roll, 4° up) after the user stops; 0 for the first 0.6 s; pauses tracking on the face meanwhile |
| Thinking after a wake | `HybridRuntime(thinking_observer=...)`, `MovementManager.start_thinking` / `stop_thinking`, `GeminiLiveHandler.request_replay` | The clip's speech end starts the twirl; an activation that opens no conversation stops it; Gemini hearing the replayed request does not perk the antennas back to listening, and its speech end re-arms the hold |
| Miss | `GeminiLiveHandler._show_missed`, `MovementManager.drop_attention` | A silent turn with no tool call and no interruption: release the hold, queue `uncertain` |
| Head lift | `ActivationAcknowledgementMove` | 0.35 s relative lift of −8° pitch (negative looks up); antennas and body untouched; returns to the captured pose |
| Antenna layer | `MovementManager._calculate_blended_antennas`, `_perk_antennas` | Worker-thread only; the one place antenna commands are finalized |
| Triggers | `acknowledge_activation`, `set_listening`, `set_speaking`, `set_conversation_active`, `go_to_sleep`, `drop_attention` | Thread-safe command-queue APIs |

`set_speaking(True)` releases the hold even when head tracking is off; the
tracking handoff that follows is unchanged.

## Extension guide

### Safe to extend

- Tune the pose, hold time or spring by editing the constants. Keep the pose
  within the range Pollen's recorded emotions use (outward spread up to about
  ±45°; `attentive1` sits around −30°/+40°).

### Do not change without updating this document and its tests

- The cue must not be a queued move: it would wait behind wake and gaze moves.
- Speaking releases the hold; sleep and conversation close clear it.
- The speed cap must stay below the fastest recorded emotion antenna speed
  (about 8 rad/s, `surprised1`).

### Common extension path

1. Add a new trigger by setting or clearing `_attentive_until` in the worker's
   command handler.
2. Drive it with `_AntennaClock` in `tests/test_moves.py`.
3. Check it on the robot.

## Constraints, privacy, and failure modes

- Antenna direction comes from the SDK constants: neutral is ±10°
  (`INIT_ANTENNAS_JOINT_POSITIONS`), sleep is ±175° folded
  (`SLEEP_ANTENNAS_JOINT_POSITIONS`). The alert pose spreads in the same
  direction as neutral, like the recorded `attentive` emotions.
- While attentive, the alert pose overrides antennas from any move, including an
  emotion played before Reachy speaks.
- Follow-up perks need the provider to report user speech with
  `set_listening(True)`. Gemini Live and the Hugging Face realtime provider do;
  GPT Live does not, so with it only the wake perks.
- A `set_listening(False)` at conversation close, while the user was mid-speech,
  re-arms the hold; it then relaxes after 8 s at most.
- No audio, images or PII are involved.

## Dependencies

- Depends on: `MovementManager` worker loop, provider `set_listening`/`set_speaking` calls, hybrid runtime `acknowledge_activation`.
- Used by: every wake path that acknowledges (acoustic, transcript, keyboard).

## Testing

### Unit tests

| File | Scenarios |
|------|-----------|
| `tests/test_moves.py::test_wake_springs_the_antennas_to_the_alert_pose_and_holds_it` | Overshoot past the alert pose, settle, hold through listening; the left antenna holds through the pause before an answer |
| `tests/test_moves.py::test_the_head_tilts_while_he_works_out_an_answer` | No tilt for 0.6 s, then full; antennas still; talking again or speaking eases it out |
| `tests/test_moves.py::test_a_wake_request_starts_the_tilt_when_the_speaker_stops` | `start_thinking` tilts after 0.6 s without a listening edge; `stop_thinking` keeps the alert pose |
| `tests/test_moves.py::test_the_thinking_tilt_holds_the_tracked_face_and_hands_the_hold_to_the_answer` | Tracking pauses on the face; the answer keeps the hold; no answer resumes tracking |
| `tests/test_moves.py::test_tracking_that_starts_mid_tilt_holds_the_head_level_not_tilted_twice` | Tracking starting mid-tilt holds the level head |
| `tests/test_gemini_live.py::test_hearing_the_replayed_request_does_not_stop_the_thinking_tilt` | The replayed request perks nothing; its end re-arms the hold; later speech perks again |
| `tests/test_moves.py::test_dropping_attention_relaxes_the_antennas_at_once` | `drop_attention` releases before the 8 s hold ends |
| `tests/test_moves.py::test_antenna_sway_and_perk_are_not_touches` | Sway and perk, measured 0.1 s late, never read as a bent antenna |
| `tests/test_gemini_live.py::test_a_turn_with_no_answer_and_nothing_done_looks_unsure` | Spoken, interrupted and tool turns show nothing; a silent empty turn plays `uncertain` once |
| `tests/test_moves.py::test_answering_releases_the_alert_antennas_smoothly` | Speaking releases; no snap; back to move antennas in 0.5 s |
| `tests/test_moves.py::test_alert_antennas_release_without_an_answer` | Timeout, conversation close and sleep each release |
| `tests/test_moves.py::test_following_turns_perk_again_when_the_user_speaks` | Listening alone perks |
| `tests/test_moves.py::test_perk_out_of_the_sleep_pose_is_speed_capped` | Per-tick change ≤ 6 rad/s from the folded sleep pose |
| `tests/test_moves.py::test_activation_acknowledgement_is_worker_owned_relative_and_returns_to_start` | Head lift is relative, leaves antennas and body yaw, returns exactly |

### Simulator / end-to-end tests

| Command or artifact | Scenarios |
|---------------------|-----------|
| Pending: on the robot | Say "Reachy": antennas flick out and hold; they drop when he answers; check the motion is clearly visible from across the room and not noisy in the mic |
| Pending: on the robot | Ask something slow (a web picture): the head tilts until he answers and eases back as he speaks; with someone in view he stays on their face |

### Test commands

```bash
REACHY_MINI_SKIP_DOTENV=1 .venv/bin/pytest tests/test_moves.py -q
REACHY_MINI_SKIP_DOTENV=1 .venv/bin/pytest tests/ -q
.venv/bin/ruff check . && .venv/bin/ruff format --check . && .venv/bin/mypy --pretty --show-error-codes
```

2026-10-25: `tests/test_moves.py` 29 passed; full suite 1,939 passed, 4 opt-in
skips, 2 expected warnings; ruff, ruff format and mypy clean.

## Changelog

| Date | Change |
|------|--------|
| 2026-10-25 | Initial implementation: antenna perk and hold, head lift replaces the nod. |
| 2026-10-28 | Waking from sleep: no head lift after the rise (it dipped the head back down); `test_sleep_holds_the_pose_until_an_activation_wakes_him`. |
| 2026-10-28 | Bending an antenna wakes him too (same cue); see [antenna-touch-wake.md](../plans/antenna-touch-wake.md). |
| 2026-11-15 | Thinking twirl on the right antenna while he works out an answer; a silent, empty Gemini turn relaxes the antennas and plays `uncertain`. Silent turns with no tool were 13 in the week of logs to 2026-11-15. |
| 2026-12-09 | After a wake the thinking cue starts when the request clip closes. Before, it waited for Gemini's voice detection on the replayed request: 2 questions on 2026-12-09 showed under 1 s of twirl after 5–6 s of silence. |
| 2026-12-09 | The thinking twirl (right antenna ±22°) is replaced by a head tilt, 8° sideways and 4° up, eased in and out; Eduardo found the twirl odd. Tracking pauses on the face while he tilts. |
