# Feature: Name ear

- Status: `in-progress` (built 2027-01-02, off by default; measured on saved clips, not yet tried live)
- Last updated: 2027-01-02
- Plan: [Make Richie as dependable as a smart speaker](../plans/smart-speaker-parity.md), step 5

## Overview

After the wake model fires, Reachy checks that his name was really said. Today he transcribes the audio and looks for
the name in the text, and the speech models often write a short, far or child's "Richie" as something else. The name
ear asks a narrower question of the same audio: does it hold his name, yes or no? It is a small classifier on the
inner states of the speech model that is already loaded, trained on the household's own clips. No words are decoded.

Out of scope: which sounds reach the check at all (the wake heads decide that), sleeping wakes, and room-transcript
wakes.

## User-facing behavior

`WAKE_NAME_EAR` in `.env`:

- `off` (default): nothing changes.
- `log`: every acoustic wake is also scored by the ear and the verdict goes into its wake record. The transcript check
  still decides.
- `on`: awake, the ear alone decides an acoustic wake. The transcript check, second look, language check and trusted
  shortcut are skipped for it. Asleep, the transcript check still decides, because there the name must lead the
  sentence, which the ear cannot tell; the ear is only noted.

`WAKE_NEAR_FIRES=1` (off by default, needs `WAKE_NAME_EAR=on`) also asks the ear about **near fires**: awake, when a
waking head reaches 83% of its threshold without firing. The ear listens there and 0.4 and 0.8 s later, and wakes him
at 1.5 over its own threshold, where a real fire needs 0. Anything less stays silent, and a real fire in between takes
over.

If the ear cannot answer (no file, another speech engine, a server error, a timeout), the transcript check decides as
it does today.

## Architecture

```mermaid
flowchart LR
  Fire[Wake model fires] --> A[3 s up to the fire]
  A --> E[Speech server /v1/audio/name]
  E -->|score at or over threshold| W[Wake]
  E -->|under| B[Same plus 0.4 s]
  B --> E2[Score again]
  E2 -->|over| W
  E2 -->|under| R[Rejected]
  E -. no answer .-> T[Transcript check]
```

On the server the clip becomes a mel spectrogram and runs through the first 10 of 18 encoder layers of Qwen3-ASR 0.6B
(39 steps of 896 values). The head normalises each step, projects it to 64 values, mixes neighbours with one
convolution, pools by attention and gives one score. The score is the mean of three copies trained from different
seeds. The head runs in numpy, so the server gains no dependency.

The second listen exists because the wake model sometimes fires before the name is over.

## Canonical files and contracts

| Area | File or interface | Responsibility / contract |
|------|-------------------|---------------------------|
| Scoring | `scripts/whisper_server.py` (`NameEar`, `head_scores`, `load_name_ear`) | `--name-ear PATH`; refuses a file trained on another model; runs without the ear when it cannot load |
| Endpoint | `POST /v1/audio/name` | Multipart `file`; returns `{"score", "threshold"}`; 404 with no ear loaded; goes before background clips |
| Client | `local_audio_backends.OpenAICompatibleLocalSTT.name_margin` | Score minus threshold; 0 or more is the name |
| Decision | `hybrid_runtime._name_ear_hears`, `_run_activation` | The two listens, the record, and the fallback |
| Near fires | `OpenWakeWordDetector(report_near=…)`, `NEAR_FIRE_SHARE`, `WakeWordDetection.near`, `hybrid_runtime._check_near_fire` | Reported at most every 3 s; the wake record has `near: true` |
| Setting | `config.WAKE_NEAR_FIRES` | Flag, default off |
| Setting | `config.WAKE_NAME_EAR`, `scripts/start-reachy.sh` | `off`, `log` or `on`; the launcher passes the file only for `log` and `on` |
| Model file | `wake-models/name-ear.npz` in the app's data folder (`NAME_EAR_MODEL` overrides) | Never in git: it is trained on household audio |

Fields of `name-ear.npz`: `model` (speech model id), `layer`, `threshold`, and the weights `in_w`, `in_b`, `pos`,
`conv_w`, `conv_b`, `att_w`, `out_w`, `out_b`, each with one row per copy.

Each wake record gains `ear` (heard or not), `ear_margins` (one or two listens) and `ear_s` (seconds from the check's
start to the verdict). With `on`, `heard_by` is `"ear"`.

## Measurements

See "Name ear" in the [scoreboard plan](../plans/wake-word-scoreboard.md) for the numbers, their sizes and their
limits.

Near fires, replayed on 14 days of saved clips with ears that had not seen the day scored (2027-01-02). "Calls" are the
23 confirmed ones no head fired on; the wide count accepts a near fire up to 3 s before the marked moment.

| Raw score asked from | Ear score needed | Calls, strict / wide | Added false wakes a day (95%) | Asked a day |
|---|---|---|---|---|
| 0.60 | 2.5 | 4 / 8 | 0.50 (0.06–1.80) | 2,516 |
| **0.75** | **2.5** | **4 / 7** | **0.53 (0.06–1.91)** | **874** |
| 0.85 | 2.5 | 2 / 5 | 0.54 (0.07–1.96) | 264 |

None woke on the 284 clips a person had marked as not his name. Only about a third of near fires had usable audio, so
the daily rates are extrapolated, and the two added passes may be real calls.

## Extension guide

- A retrained head needs only a new file. Keep the field names, and set its `threshold` from cross-validated scores,
  never from the sealed days.
- A new speech model, another layer or another window length needs a new head: its states mean something else.
- Do not add the ear's score to the transcript's verdict without measuring it: most wakes only the transcript passed
  score far under the threshold, so a mix adds little.
- The trainer is not in the repository. The one-off scripts are in `~/name-ear` on the Mac mini.

## Constraints, privacy and failure modes

- Audio goes only to the local speech server. Logs hold scores and timings.
- The ear shares the speech server's single turn, so a clip being transcribed delays it.
- It was trained on fires of the wake heads in use up to 2027-01-01. New heads fire on other sounds: watch it in `log`
  mode after a change of head.
- In `log` mode the second listen can be missing when the transcript check rejects the wake first. The number of
  values in `ear_margins` shows it.

## Testing

`tests/test_name_ear.py`: a heard name wakes him without a transcript, the second listen, the fallback when the ear
fails, `log` mode and sleep leaving the decision to the transcript, the client's margin, the endpoint with and without
an ear, a missing or foreign model file, the head's arithmetic, and the setting.

```bash
pytest tests/test_name_ear.py -q
```

## Changelog

| Date | Change |
|------|--------|
| 2027-01-02 | Near fires (`WAKE_NEAR_FIRES`), off by default. |
| 2027-01-02 | Built, off by default. |
