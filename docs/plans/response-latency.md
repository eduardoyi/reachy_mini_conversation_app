# Reduce response latency

2026-12-04 · Deployed and measured · Issue #628

Find a removable wait in conversation and action execution, measure it locally, then review the changes and run the full gate. Keep privacy boundaries, cancellation, action ordering and motion limits intact. Accept an improvement when a repeatable comparison shows lower latency and regression tests pass. Document results in the affected feature guides. End-to-end speed depends on the provider, network and robot and requires a separate timed device run.

## Local measurements on 2026-12-04

- Hugging Face overlapping replies, seven fake-provider runs. Median time from queuing the active reply's completion to sending the rejected request again fell from 501.399 ms to 0.067 ms. Review found a late rejection could also lose the request. Regression tests exercise both event orders and a missing completion event. Unknown active replies keep their backoff.
- Continuous transcript activation, 5,000 local calls with a full 20-second, 16 kHz ring in 1,000 chunks. Reading activation context fell from 81.1 to 2.0 microseconds per call. The snapshot strategy still sees the recorded samples.
- Home weather by name, two sequential fake-HTTP tool calls. The second call skips its geocoder request and gets a fresh forecast. Changing home configuration triggers a new lookup. Concurrent first calls can both resolve the home name.

The local measurements isolate individual operations. Production timings follow below.

## Verification

- `pytest tests/test_huggingface_realtime.py tests/test_weather.py tests/test_hybrid_runtime.py -q` passed all 294 focused tests.
- `ruff check . --fix && ruff format . && mypy --pretty --show-error-codes && pytest tests/ -v` passed. Ruff left all files unchanged, mypy checked 199 source files, and pytest reported 3,681 passed, four skipped and two warnings. The skips cover the optional wake simulator, native speaker, SDK flush and Gemini audio chunk smoke tests.
- `git diff --check` passed.

## Robot deployment and timing, 2026-12-04

Deployed `3a401dd` → `1be5367` with `bash scripts/deploy_mini.sh`. Reachy passed its startup and one-minute health checks.

| Median on the Mac mini | Before | After |
| --- | ---: | ---: |
| Spoken clock request, prompt end to local command recognized | 2.296 s | 2.278 s |
| Same request, prompt end to logged completion after playback | 5.157 s | 5.274 s |
| Live Gemini, text submitted to first returned audio | 0.526 s | 0.557 s |
| Home weather tool, five warm real forecasts | 0.196 s | 0.204 s |

Five identical English clock prompts per revision were played through the Mac mini speaker into the running robot. Two before and three after produced a confirmed local clock reply within 16 seconds. Completion times were 5.198 and 5.116 seconds before, and 6.143, 4.538 and 5.274 seconds after. Earlier baseline experiments used other prompts and are excluded. The clock test timed the app's completion marker. Speaker onset was not independently recorded.

The separate Gemini test used five fresh real provider sessions per revision, a fixed text question and the app's Gemini handler with camera and memory disabled and isolated movement dependencies. It measured audio returned to the handler. Weather already has home coordinates configured, so both versions skipped geocoding. The robot uses Gemini, so its ordinary turns do not exercise the Hugging Face retry change. These samples show no measurable overall speedup.

## Isolated light rollout

Reuse the current light inventory within one request. Verify the isolated release with lint, formatting, strict typing and the complete test suite. On the robot, use one guarded bulb, verify each change through the hub, restore the original state and check restart health. Roll back on a failed check. Voice changes stay out of this release.

From the isolated checkout, `ruff check . --fix && ruff format . && mypy --pretty --show-error-codes && pytest tests/ -v` passed. Ruff left 382 files unchanged, mypy checked 199 source files and pytest passed 3,682 tests in 320.85 seconds. Four optional checks skipped and the provider library emitted two warnings. The pre-deployment bulb check made four verified writes and eight inventory reads. The test restored its starting power state.

## WebRTC wakes

2027-01-01 · Built and tested in isolation. No deployment.

Measure a confirmed, locally transcribed request through GPT-Live 1.2. First separate setup,
routing and provider time, then remove waits, check cancellations and verify each tool runs once.
Accept faster first audio without more silent turns or duplicate actions. Keep the existing wake
checks. A cue must skip local commands, games and announcements. Document the switch in the README,
environment example, hybrid runtime, wake cue and GPT Live guides. No new dependencies.

- The supplied timing summary put session readiness 1.4 s before transcription and routing at
  0.6 s, with a hint on 12 of 77 wakes. Keep ready hints. Waiting for the rest costs a full
  routing call when the local transcript wins the race.
- Initial WebRTC experiments sent the request immediately at readiness. With no eagerness override,
  6/50 were silent within 10 s, versus 3/50 at high eagerness. First speech median/p90 was
  1.72/2.37 s and 1.55/1.99 s respectively. The small synthetic text test cannot measure how often
  high eagerness interrupts actual speech. Keep the configured value.
- A low-eagerness pilot with no time between readiness and activation missed 2/21 spoken replies
  with fast start and 0/36 with a 600 ms routing wait. Both misses were English chat. Cold sessions
  remain a risk. Repeat with the measured prewarm lead for the main comparison.
- A separate warm probe heard speech on 8/8 bare acknowledgments and 8/8 synthetic noisy-room
  seeds. These were text with silent RTP. The partial-turn reminder was exercised with a fake peer.
  No device, household content, live microphone, camera, or real tool effects were used.
- Ten fake silent peers per setting reached the backend exactly once each, median 2.500 s before
  and 2.000 s after. Keep one backend path. Racing Luna with an unclaimed turn would add cost and
  could duplicate effects. A short local sound avoids guessing a language or adding a spoken filler.

### Warm comparison protocol

Use the same script in two processes with `HYBRID_WEBRTC_FAST_START` off and on. Each starts 80
fresh GPT-Live 1.2 WebRTC sessions, four at a time, with voice lino, low eagerness, silent RTP,
no video or memory, and a synthetic one-sentence reply instruction. Hold context for 1.4 s after
readiness. Start the clock at `HybridRuntime.activate("wake_word", addressed_text=...)` with a
completed transcript, no remaining recognition work and a simulated 600 ms no-hint router.
Time `say`, the local sound and first nonquiet provider PCM separately. Observe for 10 s.
Review assistant transcripts for repeated answers and log simulated tool names. Luna
(`gpt-6-luna`, priority) chooses between an indoor thermometer returning 21 °C and a door parcel
counter returning three. Use 20 requests per language and kind, repeating five chat questions
(snow, rainbow, Rome, cats, bees) and four tool phrasings in English and Spanish.
The measured interval excludes wake recognition, speech detection, transcription, physical speaker
latency and final answer completion. The simulated router gives an upper estimate of savings when
a hint is still outstanding. A ready hint costs no wait in either version.

### Warm results

Seconds, median / nearest-rank p90. Each row has 20 requests per setting.

| Request | Activation to voice, off | Activation to voice, on | Turn sent to voice, off | Turn sent to voice, on |
|---|---:|---:|---:|---:|
| English chat | 2.011 / 2.462 | 1.500 / 2.108 | 1.409 / 1.861 | 1.499 / 2.108 |
| Spanish chat | 1.992 / 2.263 | 1.501 / 1.656 | 1.389 / 1.662 | 1.500 / 1.653 |
| English tool | 2.261 / 3.027 | 1.875 / 2.160 | 1.660 / 2.426 | 1.874 / 2.159 |
| Spanish tool | 2.397 / 2.763 | 1.816 / 2.069 | 1.796 / 2.162 | 1.815 / 2.069 |
| All 80 | 2.162 / 2.763 | 1.625 / 2.108 | 1.560 / 2.162 | 1.623 / 2.108 |

With fast start on, `emit` returned the cue after 0.84 ms median, 2.43 ms p90. Each trial used
a fresh runtime, so the 45 s cooldown never applied. Earliest cloud audio was 1.045 s.
Both arms had 0/80 silent, 0/80 observed double answers and 0 wrong, missing or repeated tool
calls in the 10 s window. Each had three warnings for extra delegations without a new transcript,
which the existing guard rejected. Short lead-ins followed by a single result count as one answer.
The improvement comes from getting the turn to Live sooner. Model response time alone did not improve.
Keep fast start on by default for the usual prewarmed path. Check cold readiness and speaker echo
before rollout. The comparison cannot establish that the timeout change alone helps live traffic.
Four English requests got a different language before, none after in this sample. Some tools
got two brief lead-ins in both arms. One bare acknowledgment was in French. Do not infer language
reliability from synthetic text. Estimated spend for all probes including pilots and interrupted
batches was about $4.4 at repository rates, using the 15 s WebRTC minimum. No account bill checked.

### Verification on 2027-01-01

The first gate stopped at 2,103 passed when main changed. Fast-forwarded to `af65502a`, which
restores the original request VAD, and restarted the gate. The live comparison predates that merge
and begins with text already available, so it did not exercise either version of the VAD.
Using the frozen dev, sim, wake-runtime and wake-benchmark groups, with the virtual environment
active and `REACHY_MINI_SKIP_DOTENV=1`:

- `pytest tests/test_hybrid_runtime.py tests/test_openai_live.py tests/test_openai_live_hybrid.py tests/test_openai_live_webrtc.py tests/test_config.py -q` passed 490 tests.
- `ruff check . --fix && ruff format . && mypy --pretty --show-error-codes && pytest tests/ -v`
  passed. Mypy checked 209 files. Pytest passed 3,977 with four opt-in skips (wake simulator, native
  speaker, SDK flush and Gemini chunks) and 13 warnings (two synthetic Gemini statuses and 11 NFC
  thread exceptions involving a mock port). `git diff --check` passed. No deployment.

## Room noise

2027-01-01. Starting from `c900e05f`, isolate the delay, then compare the smallest fix against a
simultaneous control. Require faster typical audio without extra silence, duplicate replies,
tool errors or interruptions. No new dependencies, robot, household input or deployment.

Synthetic English and Spanish chat and tool requests went through HybridRuntime and GPT-Live 1.2
over WebRTC. Luna could read a fake thermometer or count fake parcels. Measure from activation
with text already available to first provider audio, excluding the local cue. Report median and
nearest-rank p90 seconds among audible replies. Silence means no audio within ten seconds.
Each batch ran interleaved with its own clean control, 12 trials per row.

| Change | Audio median / p90 | Silent | Luna fallback |
|---|---:|---:|---:|
| Clean | 1.51 / 1.90 | 0 | 1 |
| Generated video, 2 fps | 1.49 / 1.89 | 0 | 0 |
| 12k instruction characters, tool names and 4.8k synthetic memory characters | 1.65 / 1.93 | 0 | 0 |
| Room context released just before turn | 2.37 / 3.32 | 0 | 5 |
| Immediately ready instead of 1.4 s warm | 1.55 / 2.06 | 1 | 1 |
| Pink noise, −43 dBFS | 3.62 / 4.70 | 4 | 11 |
| TV speech over noise | 2.87 / 4.73 | 4 | 7 |
| Six overlapping synthetic voices over noise | 4.12 / 5.36 | 3 | 9 |
| Second clean control | 1.45 / 2.15 | 0 | 1 |
| Combined, low eagerness | 4.17 / 4.46 | 6 | 10 |
| Combined, cold | 4.52 / 4.79 | 6 | 12 |
| Combined, medium | 3.85 / 4.39 | 6 | 10 |
| Combined, high | 3.26 / 8.72 | 3 | 10 |
| Continued speech, low | 5.97 / 6.71 | 0 | 7 |
| Continued speech, medium | 5.94 / 6.54 | 0 | 6 |
| Continued speech, high | 5.83 / 6.10 | 0 | 2 |

Combined used TV for chat and babble for tools. Median first text went from 1.25 to 4.00 s.
No eagerness level spoke over continued speech with a half-second pause. High had a long tail
under noise. Leave eagerness and video unchanged. One TV request missed a tool. Context alone
produced a duplicate parcel count when Live echoed the question and delegated at 2.23 s after
fallback at 2.00 s. Reject that matching echo for three seconds or until reply audio.

Eight trials per pilot arm gave median 4.03 s unchanged, 3.20 s at 1/8 mic level, 4.56 s at
1/32 and 2.68 s dropping frames below RMS 1600. Rejected 1600 because a −32.5 dBFS synthetic
interruption never crossed it in three seconds offline. Stopped the exploratory comparison
and matched a second run using the ordinary speech threshold. Loud TV or babble often
crossed 500 immediately. The filter targets quieter backgrounds.

### Matched comparison

Both arms ran simultaneously with video, long instructions, context release and low eagerness.
The control disabled both the mic filter and the late echo check. Each arm used 32 turns,
eight per language and intent combination. Of those, 24 had pink, TV or babble at −48 to
−44 dBFS and eight had louder TV or babble. The turn went out within 19 ms of activation.

| Result | Before | After |
|---|---:|---:|
| First audio median / p90 (s) | 4.10 / 4.52 | 2.67 / 4.84 |
| First text median / p90 (s) | 3.90 / 4.37 | 2.47 / 4.65 |
| Audible within three seconds | 6/32 | 17/32 |
| Silent at ten seconds | 6/32 | 1/32 |
| Fallback | 28/32 | 23/32 |
| Missed tools | 1 | 0 |
| Wrong tools, repeats or double answers observed | 0 | 0 |
| Quieter backgrounds, median audio (s) | 4.04 | 2.54 |
| Louder backgrounds, median audio (s) | 4.25 | 4.31 |

Enable `HYBRID_WEBRTC_QUIET_OPENING` by default for complete fast openings. It helped typical
quiet rooms. The audible p90 rose 320 ms and excludes silent turns. Of 26 pairs audible on
both sides, 15 improved, with a median paired gain of 275 ms. Do not extrapolate to loud rooms.
The next target is context release, especially the remaining 23 fallbacks.

A further 12 turns per arm continued the question 300 ms after handover with macOS voices
at −22 or −32.5 dBFS. Median / p90 audio was 5.82 / 6.75 s before and 5.85 / 6.17 s after.
One control started speaking just before the last word ended. None did after. Both arms had
one silence with incomplete recognition (partial text before, whitespace after). Ten seconds
can miss a late duplicate or reply. The test did not cover whispers below threshold, real
speakers or microphone gain. Estimated additional API cost including pilots and interrupted
runs was roughly $5.6 at repository rates, without an account billing check.

### Local checks on 2027-01-01

With `REACHY_MINI_SKIP_DOTENV=1`, the eight new cases passed via
`pytest tests/test_hybrid_runtime.py tests/test_openai_live.py -k 'live_echo_of_a_fallback or webrtc_room_noise' -q`.
`ruff check . --fix && ruff format . && mypy --pretty --show-error-codes` passed (209 source files).
The three concurrent groups covered all 3,989 collected tests.

- `pytest tests/games/ -v`
- `pytest tests/test_hybrid_runtime.py tests/test_openai_live*.py tests/test_config.py tests/admin/ -v`
- `pytest tests/ --ignore=tests/games --ignore=tests/admin --ignore=tests/test_hybrid_runtime.py --ignore=tests/test_config.py --ignore-glob='tests/test_openai_live*.py' -v`

All groups passed (457, 980 and 2,548). Four opt-in tests skipped (wake simulator, native speaker,
SDK flush and Gemini chunks), with 13 warnings. Loading the two original runtime modules from
`c900e05f` in memory reproduced four failures in the eight new cases (voice, reply, timeout and
duplicate delegation). `git diff --check` passed.
