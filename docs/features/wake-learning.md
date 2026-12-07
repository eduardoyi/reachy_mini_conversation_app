# Feature: Wake learning

- Status: `in-progress` (live on the Mac mini since 2026-10-31; fixed test days and weekly training built 2026-12-01, not deployed yet)
- Last updated: 2026-12-01
- Plan: [wake-word-scoreboard.md](../plans/wake-word-scoreboard.md)
- Related: [Wake word](wake-word.md), [Wake clip capture](wake-clip-capture.md), [Phone admin app](phone-admin-app.md)

## Overview

Reachy's wake word improves from the household's own audio, measured instead of tuned by hand.

- **Daytime.** The app logs what the wake model hears (its input features, not audio), a record of every wake event
  with its clip, and a *shadow* wake head that only notes where it would have fired.
- **Each night**, a job does four things:
  - labels the day's clips with the local speech server;
  - counts how many calls each head pair would have caught and how often it would have fired over whole days;
  - keeps the day in an archive past the clips' 14 days, so the fixed test days and training data stay;
  - one night a week, trains a challenger and keeps it only if it beats the live head on the test days;
  - offers Eduardo a switch when the shadow head has clearly earned it, after a week beside the live head.
  - picks the clips to check from the day before; after nights that failed, from every day since the last list
    (newest first, up to 7 days, `days_to_ask`).
- **The household's part** happens in the phone admin app in under a minute: "He missed me", a short daily clip
  check, recording their own calls, and approving a switch.

Targets (agreed 2026-10-31): at least 19 of 20 calls answered the first time, at most 1 false wake a day.

Two layers (agreed 2026-11-01): he wakes whenever he hears his name, said to him or about him; once awake he
decides whether it was for him, and answers only then. The wake model learns the first; the scoreboard counts
the second as "spoke when you were talking about him". The deciding layer is not built yet.

## User-visible behavior

- **"You didn't hear me" / "No me escuchaste" / "Non mi hai sentito" / "Você não me ouviu"** said after he wakes:
  - the minute before that wake is kept as a missed call;
  - he says "Sorry about that. I'll learn from it." (or the Spanish, Italian or Portuguese line);
  - this is a quick command and never reaches the conversation.
- **"He missed me" in the phone app** (Home, or long-press the app icon) keeps the minute before now.
- **"No estábamos hablando contigo" / "nadie te llamó" / "I wasn't talking to you" / "non parlavo con te" /
  "não era contigo"** said after he wakes, with or without his name:
  - that wake is marked: he shouldn't have answered. When the night finds his name in its clip, you were talking
    about him, not to him: he was right to wake (his name, for the wake model), it is no false wake, and it is
    one "spoke when you were talking about him". With no name found, the night can't tell noise from a name it
    missed, so the clip is asked about;
  - he goes back to waiting for his name without a word (a quick command, never the conversation);
  - said later in a conversation, the conversation's `end_conversation` tool marks it the same way.
- **"Woke for nothing" in the phone app** (Home, next to "He missed me") marks his latest wake, if it was in the
  last ten minutes, and ends its conversation if it is still going.
- **Sent to sleep within a minute of waking** ("a dormir", by voice, the conversation or the phone): when the
  night finds no name in that wake's clip, it counts as a false wake for now and the clip is asked about. With
  the name in it, someone called him to send him to sleep, and it stays a call.
- **An antenna bend** keeps the 15 s before it; the night looks there for a call that went unheard.
- **Recording a voice**:
  - a phone flow walks one person through about 20 calls from around the room;
  - Reachy records each on his own microphones and wakes for none of them;
  - a take that was too quiet or too long is not kept.
- **Clips to check**: up to 30 a day, where the automatic signals are least sure: missed calls first, then his
  name a few seconds before a wake that answered (the scoreboard counts it as a first call he missed, and until
  2026-11-16 only the speech model vouched for it), antenna touches and transcript wakes the accurate check
  doubted, then the rest. "Did someone say his name?"
  Yes asks "To him or about him?"; No and Not sure end it there. "Is this the call he missed?" is just yes or
  no. Each answer overrules the speech model and the logs. Writing an answered clip into a new list asks it
  again; the old answer counts until the new one. Taking an answer back (Back on the phone) writes an
  `"undone"` line to `answers.jsonl` that forgets every earlier answer to that clip, so it waits again.
- **Switching**:
  - when the shadow pair caught clearly more calls than the live pair over a full day without firing more, or as
    many calls on a fifth fewer fires, at its own threshold or at another that held up (below), one push offers
    it with the numbers;
  - "Switch" makes it live the next time Reachy is idle, and Undo stays for 7 days.
- **Scoreboard**: this week's calls answered the first time, false wakes a day, by TV on or off, how often he
  spoke up when you were talking about him, and how many times the live and shadow heads heard his name.

## Architecture and data flow

```mermaid
flowchart LR
  subgraph App[Conversation app, all day]
    Det[OpenWakeWordDetector<br/>main + live + shadow heads] -->|frame_observer| FL[WakeFeatureLog<br/>wake-features/day/*.f16]
    Det -->|near miss / shadow| Rec[WakeClipRecorder]
    RT[HybridRuntime] -->|wake, notes, name_heard,<br/>antenna, missed| Rec
    Rec --> Clips[(wake-clips/day/<br/>*.wav + events.jsonl)]
    CA[Control API<br/>/wake/missed, /wake/false, /wake/take] --> RT
    CA -->|save_recording| Store
  end
  subgraph Night[reachy-wake-nightly, 02:15]
    Label[label_day: speech server<br/>name located, no words] --> Moments[day_moments + answers]
    Moments --> Score[score_day / evaluate<br/>calls caught, fires per day]
    FL --> Score
    Score --> Offer[propose switch]
    Moments --> Train[scripts/wake_train.py<br/>WAKE_TRAINER_PYTHON]
    Train --> Shadow[new shadow head + restart]
    Moments --> Queue[review_items] --> Store
    Score --> Board[scoreboard] --> Store
  end
  Clips --> Label
  Store[(wake-learning/<br/>queue, answers, scoreboard,<br/>models, recordings)] --> Admin[Admin app<br/>card, clip check, switch, push]
  Admin -->|answers, switch, undo| Store
  Admin --> CA
```

### What counts as what (`nightly.day_moments`)

- **Call** (his name, to him):
  - a fire whose name check passed (or a trusted fire that went on to wake him), unless one of the rules below
    applies;
  - for a transcript wake, only the name the night located in its clip: the wake is logged when the sentence
    ends, often seconds after the name. With no name located, the sentence (its speech, from a second
    before) is unknown. On the scoreboard a name inside that sentence is the call itself, not an earlier
    one he missed (2026-11-03: about half the names training used were these sentence ends);
  - a name the speech server located in any kept clip (including one found in a fire's 10 s pre-roll more than
    2.5 s before the fire, which is an earlier call he missed);
  - a household "To him" (or a yes to "Is this the call he missed?").
- **Mention** (his name, about him):
  - a wake someone said was not for him (`said: "not_called"`: by voice, in the conversation or from the
    phone) whose clip holds his name;
  - a household "About him".

  Calls and mentions are both his name (`DayMoments.named`): the wake model trains on both as yes, and a head is
  scored on catching both.
- **Not a call** (nobody said his name):
  - a fire or shadow fire whose clip holds no name at all;
  - a household "No".

  An automatic "no name" within 3 s of his name is dropped (the check misses names), but a person's answer
  always stands.
- **Unknown:**
  - the minute before a "missed" mark, or the 15 s before an antenna touch, when no name was found there;
  - a wake told "not for me", sent to sleep within a minute, or where nothing was asked (`request_chars` 0),
    when the night found no name in its clip: the live check heard one to wake him, so only someone's answer
    settles it. Its clip is asked about.

  Unknown stretches are never used as calls or non-calls.

The name check is a feature here, never the only label: in the 2026-10-29 benchmark it heard the name in 15–19 of
28 real calls.

### Scoring (`nightly.score_day`, `evaluate`)

- **Inputs.** Every 16-frame window of the feature log is scored by each head; scores per head file are cached
  per day.
- **Pairing.** A pair is the main head and an extra head scaled onto its threshold, which is what the detector
  does.
- **Calls caught.** Times his name was said (calls and mentions) with a window over the threshold between 0.6 s
  before and 1 s after them. The JSON keeps the keys `calls_caught` and `calls`.
- **Fires per day.** Fires (one per 3 s) more than 20 s from his name or an unknown stretch, per 16 hours of
  listening.
- **Test days** (`testset.json`, 2026-12-01). Every head is compared on the same fixed days, never trained on:
  every other day of the oldest 14 the first time there are 14 (`TEST_DAYS`). On the mini these are 2026-11-17,
  19, 21, 23, 25, 27 and 29, five of them with about 30 household answers. A head's numbers there are split by
  kind of name (`BenchResult`): the household's `confirmed` calls, the wakes he `answered` (which the live pair
  catches by construction, so they favour it) and the names only the speech model found (`speech_only`).
  Before this, live was scored on 14 days, the shadow on the days since it started and the challenger on the
  newest two, so the nightly numbers could not be compared.
- **Archive** (`wake_learning/archive.py`). Each night keeps every past day's `events.jsonl`, the clips the
  household answered about and its feature log under `wake-learning/archive/`, mirroring the app's folders. The
  store and the night read a day from there once the app has deleted it. Other clips still go after 14 days.
  Days stay 120 days (`archive.KEEP_DAYS`, about 150 MB of features a day); test days stay for good.
- **Switch offer.** The shadow must have run beside the live pair for at least 7 days (`MIN_SHADOW_DAYS`) and
  still beat it on the test days (`beats_on_test`). Then, over the days since the shadow started, it must catch
  at least 2 more calls (and 5% more) than the live pair, with fires no higher than the live pair's plus 0.5 a day;
  or catch as many calls on at most 80% of the live pair's fires (`SWITCH_FIRES_SHARE`). If it does not at its
  own threshold, the threshold that catches the most calls on no more fires than live is tried
  (`shadow_switch`), and offered only if the threshold picked on either half of those days, tested on the other
  half, caught as many calls as live there on no more fires. The offer carries that threshold (`threshold` in the
  proposal) and the switch makes the head live at it. On 2026-11-12 `house-20261108` fired more than live at its
  0.85 and was never offered, while at 0.9 it caught 77 of 111 calls against live's 66 on fewer fires; it was
  switched in by hand.
- **Challenger** (one night a week, `WAKE_TRAIN_WEEKDAY`, Monday by default). It starts from the live head's
  weights (`scripts/wake_train.py` loads either head's shape) and trains on every kept day but the test days,
  so training data grows past 14 days; room-sound windows are shared out across the days (`HOUSE_NEGATIVES`).
  Its names to learn are only those someone vouched for (`DayMoments.vouched_only`): the household's answers
  and the wakes he answered. A name only the speech model found becomes unknown, since the household said no to
  97 of 237 of those it was asked about; its "no name" on a fire stays a non-call, as a fire is rarely a call.
  Its threshold (0.4 to 0.99) is the one that catches the most names on the test days without firing more than
  the live pair there. It becomes the shadow only if, there, it is clearly better than the live pair (the
  switch margin) and catches no fewer of the household's confirmed calls, and is better than the current
  shadow. From 2026-11-12 to 12-01 the old rule, a challenger only had to beat the current shadow on the newest
  two days, made six shadows in 19 nights and none ever caught up with the live head.
- **Call labels.** Training labels a call's windows from the located name end to 0.65 s after it
  (`NAME_LABEL_SHIFT_S`, 0.4 s later than the name check's end): the main head reacts about 0.4 s after the end
  the name check finds, on 140 Mac recordings. Labelled where the check put it, challengers learned to fire on
  the start of the name and fired more on sound-alikes.
- **Household recordings.** Besides the phone takes, `recordings.jsonl` holds 150 of Eduardo's and Adriana's
  September Mac-microphone calls (prompt `Mac microphone, September`), cut 0.25 s after the name the name check
  found and dated when they were made.
- **Thresholds.** An extra head's threshold stays at 0.4 or more, so its scaled score never reaches the trusted
  shortcut's 0.8.

## Contracts and configuration

| Area | File | Contract |
|------|------|----------|
| Records | `wake_learning/store.py` | `WakeLearningStore(root, clips)`: `days`, `events(day)` (notes merged); `write_queue`/`queue`/`answer`/`answers`/`clip_audio` (answers `call`, `mention`, `not_call`, `unsure`; `ReviewItem.follow_up` asks "to him or about him?" after a yes; `queue` leaves out clips answered since the list was made); `write_scoreboard`/`scoreboard`; `days()` and `events(day)` include archived days, `clip_path(clip)`, `test_days`/`set_test_days`; heads: `live`, `shadow`, `set_live`, `set_shadow`, `head_path`, `propose`, `proposal`, `mark_proposal_notified`, `decline`, `withdraw_proposal`, `switch`, `undoable`, `undo`, `history`; `save_recording`, `recordings_by_person`, `all_recordings`; `wake_features_directory()`, `wake_learning_directory()` |
| Feature log | `wake_learning/feature_log.py` | `WakeFeatureLog(directory, keep_days).add(frame)`; `read_runs(directory, day) -> [FeatureRun]`; `FeatureRun.windows(stride)`, `window_at(indices)` |
| Takes | `wake_learning/takes.py` | `take_finished`, `voiced_span`, `level_db` |
| Night | `wake_learning/nightly.py` | `run_night(NightSettings, NameCheck)`; `main()` is `reachy-wake-nightly`; `ensure_test_days(store, days)`; `bench_result(days, main, threshold, extra, extra_threshold) -> BenchResult`; `beats_on_test`; `DayMoments.confirmed`, `answered`, `vouched`, `speech_only`, `vouched_only()` |
| Archive | `wake_learning/archive.py` | `archive_day(clips, features, archive, day, answered_events)` (hard links, copies when it can't); `prune(archive, today, keep=test_days, keep_days=120)` |
| Benchmark | `wake_learning/benchmark.py` | `reachy-wake-benchmark [head ...]`: one JSON line per head on the test days, at its own threshold and at the one firing no more than live, with `beats_live`; reads the night's labels, asks no speech server |
| Trainer | `scripts/wake_train.py` | `--data dataset.npz (X float16 n×16×96, Y 0/1) --init reachy-official33.onnx --out head.onnx`; free batch size |
| Detector | `acoustic_wake_word.py` | `from_directory(..., shadow_head=, shadow_threshold=, frame_observer=)`; `rearm()`; `WakeScoreEvent` |
| Runtime | `hybrid_runtime.py` | `mark_missed(by=, who=) -> bool`; `mark_false_wake(by=, close=False) -> bool` (notes `said: "not_called"` on the latest wake's record, within 10 minutes); a sleep within 60 s of a wake notes `slept_after_s`; `record_name(wait_s=) -> (rate, samples) | None` (holds wakes meanwhile) |
| Control API | `control_api.py` | `POST /wake/missed {"who"}` → `{"ok": true}` or 409; `POST /wake/false` → `{"ok": true}` (and closes that wake's conversation) or 409; `POST /wake/take {"person", "prompt"}` → `{"ok", "seconds", "level_db", "reason": null|"quiet"|"too_long"}` or 409 |
| Quick command | `quick_commands.py` | kinds `missed` and `not_for_me` (both before the negation filter); `ToolDependencies.mark_missed`, `mark_false_wake` |
| Tool | `tools/end_conversation.py` | `not_for_me: true` marks the wake false (`by: "conversation"`) before closing |

| Variable | Default | Meaning |
|----------|---------|---------|
| `WAKE_LEARNING_ENABLED` | `0` | Needs `WAKE_CLIPS_ENABLED=1`. The app logs features and runs the registry's live and shadow heads (the live one replaces `LOCAL_ACOUSTIC_WAKE_EXTRA_HEAD`; a missing file is skipped, never fatal); the nightly job runs. |
| `WAKE_FEATURES_KEEP_DAYS` | `30` | Days of feature log kept (about 9 MB per hour of listening). |
| `WAKE_TRAINER_PYTHON` | (none) | A Python with `torch`, `onnx` and `numpy` for `scripts/wake_train.py`; without it the night labels, scores and offers switches but trains nothing. |
| `WAKE_BASE_SET` | (none) | A saved training set (`.npz` with `X` 16x96 windows and `Y` 1, 0 or -1 for uncertain) mixed into every night's training. On the mini: `~/wake-retrain/base-richi-acav50k.npz`, the "Richie" head's set (synthetic calls and sound-alikes in macOS voices, plus 2026-10-27 to 10-29 room clips) and 50,000 random windows of openWakeWord's ACAV100M negative features (`davidscripka/openwakeword_features`, CC BY-NC-SA, in `~/wake-retrain/oww`). Missing or malformed, the night trains without it. |
| `WAKE_TRAIN_WEEKDAY` | `0` | The night a challenger is trained: `0` (Monday, the night after Sunday) to `6`, or `off`. The other nights keep, label, score, offer switches and write the scoreboard. |
| `ADMIN_APP_SERVICE` | (none) | The app's LaunchAgent label; the night restarts the app after choosing a new shadow head. |

Files on the computer Reachy runs on (`~/.local/share/reachy_mini_conversation_app/`, owner-only):
- `wake-features/<day>/<HHMMSSmmm>.f16`: the feature log.
- `wake-learning/`, which holds:
  - `queue.json` and `answers.jsonl`;
  - `scoreboard.json` (with each head's numbers on the test days, and the test days);
  - `testset.json` (the test days, why and when they were fixed);
  - `archive/clips/<day>/` (`events.jsonl` and the answered clips) and `archive/features/<day>/*.f16`;
  - `labels/<day>.json` (name end times per clip, kept as long as the day);
  - `scores/<day>/<head digest>.npy`;
  - `models/{live,shadow,proposal}.json`, `models/history.jsonl` and `models/heads/*.onnx`;
  - `recordings/<person>/*.wav` and `recordings/recordings.jsonl`.

## Setting it up on the Mac mini

1. In `.env`: `WAKE_CLIPS_ENABLED=1`, `WAKE_LEARNING_ENABLED=1`, `WAKE_TRAINER_PYTHON=<python with torch>`
   (`~/wake-retrain/.venv/bin/python` on the mini), and `ADMIN_APP_SERVICE` (already set for the admin app).
   Keep the wake models (`LOCAL_ACOUSTIC_WAKE_MODEL_DIR`, `LOCAL_ACOUSTIC_WAKE_EXTRA_HEAD`) out of `~/Documents`,
   `~/Desktop` and `~/Downloads`: macOS asks before a program launchd started reads those, and nobody answers at
   02:15. The night refuses to start with them there. On the mini they are in
   `~/.local/share/reachy_mini_conversation_app/wake-models/`.
2. A LaunchAgent `com.eduardo.reachy-wake-nightly`:
   - program `<checkout>/.venv/bin/reachy-wake-nightly`;
   - working directory the checkout (so it finds `.env`);
   - `StartCalendarInterval` at 02:15, during quiet hours, when Reachy doesn't listen and the GPU is free;
   - log `~/Library/Logs/Reachy/wake-nightly.log`.
   - The job raises its own open-file limit to 10,240 (`feature_log.allow_open_files`): each day's feature runs
     are mapped, one descriptor each, and a day has up to about 1,600 of them, far over macOS's default 256.
3. Restart Reachy once so the feature log starts.

## Extension guide

- **Safe changes.** The thresholds grid, margins, negative sampling and queue size are constants in
  `nightly.py`. The training recipe lives in `scripts/wake_train.py`.
- **Replay scoreboard.** A full-path replay (name check, transcript wake, blind time) belongs in a new module that
  reads recorded days; see the plan's phase 4.
- **Never** let the name check alone label a clip, or let the household's answers be overruled. Never send clips,
  features or recordings off the computer, or switch a head without Eduardo's tap.

## Constraints and gotchas

- **What the test days can say.** Most household answers there are "no name" (130 of 168), and only 15 of the
  38 confirmed calls fall while the feature log ran (it stops in a conversation), so `confirmed` is a guard, not
  a measure. Clip checks on the test days add to it; a day's answers count wherever they are given.
- **What the feature log measures.** It counts a head's fires, not false wakes. The name check and the
  transcript wake are not replayed, so "fires per day" is the acoustic stage only.
- **Clip timing.** Events are timed with the wall clock when recorded (milliseconds after the audio); feature
  frames are timed as they arrive. Calls are matched within −0.6 to +1 s.
- **Buffering.** Up to 2 s of features are buffered in memory and lost if the app stops abruptly.
- **The name's spellings.** The night's name check takes the same name and spellings as the live transcript
  check (`transcript_aliases`). Whisper writes a Spanish "Ri-chi" as "richi" or "ricci" far more often than
  "Reachy", so a check on "Reachy" alone finds almost no calls. Each night logs how many clips had the name.
- **Scoreboard approximations.** False wakes are wakes where nobody said his name: a household "No", or
  woke-but-nothing-asked, sent to sleep at once, or "not for me" with no name found (until someone answers).
  `mentions` are his name said about him; `spoke_about` the ones he woke for and took as a request
  (`request_chars` not 0). Calls include names the speech server found that may have been people talking about
  Reachy, until someone answers. The scoreboard is an estimate until the replay scoreboard exists.
- **Restarts.** The shadow head loads at startup, so the night restarts Reachy after picking a new one (during
  quiet hours). A switch restarts him when he is idle.

## Testing

| Test file | Covers |
|-----------|--------|
| `tests/wake_learning/test_wake_store.py` | Queue and answers (latest wins, bad answers refused, a clip asked again); clip cut and confinement; switch (at the threshold it was offered at), undo and history; "not now" until the numbers change; recordings per person; events with notes merged |
| `tests/wake_learning/test_feature_log.py` | Runs split by gaps, start times, windows and `window_at`; pruning |
| `tests/wake_learning/test_takes.py` | When a take ends; voice span with margins; a far quiet call; level in dB |
| `tests/wake_learning/test_archive.py` | Old archived days deleted, test days kept |
| `tests/wake_learning/test_nightly.py` | Days kept past the clips' purge and scored the same from the archive, with only the answered clip kept; test days fixed once as every other of the oldest 14; a challenger trained only on its weekday, off the test days, on the wake he answered and not the speech model's names, and kept for beating live there; a head that loses a confirmed call does not beat live; a shadow offered only after a week; locating names; the name check's spellings; models behind a privacy prompt; calls, non-calls and unknowns with answers winning; mentions ("not for me" over his name, "About him") as his name but no call and no false wake, and unknowns asked about; false wakes from "not for me" and a sleep at once, and no questions about them; fires and calls caught; the clips to check (order, cap, answered skipped; his name before a wake that answered, after missed calls; up to 15 transcript wakes the accurate check doubted, woken or dropped, 30 clips in all); the scoreboard's episodes; a transcript wake's name only where located, and not a missed call inside its own sentence; a whole night with a shadow head that earns a switch; a shadow offered at a stricter threshold that held up on either half, and not when it won on one half only; the switch margin; thresholds kept out of the trusted shortcut |
| `tests/test_acoustic_wake_word.py` | Shadow fires reported, never waking; the model's float32 scores written to the records; feature frames; re-arming inside the cooldown; loading a shadow head |
| `tests/test_hybrid_runtime.py` | A rejected wake keeps the stream (no reset) and hears a repeated call, and can't be marked false; fire records; missed marks; a false-wake mark closes its conversation and a sleep soon after is noted; recording a name holds wakes |
| `tests/test_control_api.py` | `/wake/missed` (privacy refuses); `/wake/false`; `/wake/take` keeps only the voice, refuses quiet or long takes and when he can't record |
| `tests/test_quick_commands.py` | "No me escuchaste" / "you didn't hear me" mark the call; without wake clips it is not a command; "no estábamos hablando contigo" and its variants mark a false wake silently, and talk about him does not |
| `tests/tools/test_go_to_sleep.py` | `end_conversation` with `not_for_me` marks the wake false |
| `tests/admin/test_wake.py` | "Woke for nothing" relayed and audited; refused cross-origin |

`scripts/wake_train.py` needs PyTorch, which the app's environment doesn't have; it is checked by running a night
on the Mac mini (see the plan's progress log).
