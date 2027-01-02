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

With fast start on, `emit` returned the cue after 0.84 ms median, 2.43 ms p90. Earliest cloud audio was 1.045 s.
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

## Earlier room context

2027-01-02. Test the timing of the prior room transcript, then independently test whether a
finished request over noise should take the complete-turn path after the 3.5 s cap. Keep the
existing recording boundary. Require faster responses under noise without extra silence,
duplicate answers, tool errors or speech overlap. No new dependencies, robot or household data.

A confirmed prewarm already gets the instructions and tools during session creation. The
handover can add a framed transcript, a recap, an identity hint, a writing-practice note and
routing hints. WebRTC does not need a recording hint. Start only the stable transcript early,
using the existing untrusted append format. Keep media and the remaining hints gated.
The trade-off is that a confirmed wake later handled locally can now send prior room text.
The independent rollback is `HYBRID_WEBRTC_EARLY_CONTEXT=0`.

### Live comparisons

Same synthetic English and Spanish chat and two inert tools as the room-noise experiment.
The first interleaved comparison used 12 trials per row, 2 fps synthetic video, long instructions,
a roughly 2,000-character framed transcript and 1.4 seconds of prewarm after readiness.
Each row used the same pink noise, TV and babble scenes. Time to first provider audio excludes
the cue. The p90 is nearest rank among audible turns. Silence is no provider audio within 10 s.

| Room transcript delivery | Audio median / p90 (s) | Silent | Fallback |
|---|---:|---:|---:|
| At handover | 3.33 / 8.31 | 0 | 9 |
| Shorten to last 275 characters before framing | 3.87 / 5.08 | 1 | 7 |
| Session input | 2.95 / 5.04 | 1 | 4 |
| Append after session ready | 1.52 / 3.73 | 0 | 2 |

The second comparison ran five concurrent arms with the same request order. Each had
16 ordinary requests, 24 finished requests capped over louder TV or babble, 12 continuations
starting 300 ms after handover and four with speech still present at the cap. Synthetic
macOS voices and noise were queued in 20 ms frames. Local transcription returned a known
string. The room snapshot was fixed and available before readiness. This measured provider
handover, excluding local model accuracy and the capture delay.

| 40 finished requests | Audio median / p90 (s) | Text median (s) | Silent | Missed tools | Fallback |
|---|---:|---:|---:|---:|---:|
| Control | 2.66 / 4.35 | 2.69 | 10 | 7 | 12 |
| Early context | 2.59 / 4.64 | 2.37 | 10 | 6 | 6 |
| Treat finished caps as complete | 3.78 / 4.57 | 3.56 | 7 | 2 | 32 |
| Both | 2.67 / 4.64 | 2.40 | 7 | 4 | 16 |
| Both plus caller-relative mic threshold bounded at 900 RMS | 2.77 / 4.38 | 2.47 | 7 | 3 | 18 |

No wrong or repeated tool executions or duplicate finished answers observed. Missing calls
remain a problem in louder rooms. For ordinary requests alone, early context improved 11/16
pairs, median 2.56 to 2.29 s and fallback 12 to 6. The cap experiments were inactive on these
same requests. Pooling equivalent runs gives 2.58 to 2.13 s median, 4.35 to 4.54 s p90,
24/32 to 16/48 fallbacks and no silence. These are repeated prompts. On capped requests alone,
early context did not help (3.21 to 3.45 s median and 4.87 to 7.22 s p90, 10/24 silent each).
Keep early context for the repeatable ordinary-turn improvement. The mixed sample gives little
evidence of an overall voice gain on a robot that often hits the cap.

### Rejected cap changes

The post-capture check compared the last 0.8 s against 30% of the smoothed caller level,
floored by the normal threshold. It recognized 20 of the 24 finished capped clips. Replaying
the same 40 capped fixtures locally through `RequestSpeech` from `7064b7fe` with
`caller_silence_s` at the cap gave the same decisions. The live comparison used the equivalent
20 ms calculation without a name lead-in. Reclassification restored 20 cues but increased
median voice time on the capped subset to 4.30 s alone and 3.79 s with early context.

For the 12 continuations, control, early context alone and cap alone each spoke over zero.
Both together spoke over four, rising to eight with the higher mic threshold. Even though
the continuations reached Live, the answer could start and immediately break off.
A separate simultaneous check retaining the seed prompt with early context and cue still
overlapped five of 12 against zero in its control. All four still-speaking clips stayed on
the seed path in every arm with no overlap. Keep the cap, prompt, cue and mic rules unchanged.
Next investigate why seeded turns go silent under TV speech before changing endpoint decisions.
Estimated spend across 362 WebRTC sessions including pilots was about $5.9 with Luna,
using repository rates. The account bill was not checked.

### Verification on 2027-01-02

Branched from `eade5d12` and merged `origin/main` before the experiment. After dropping the
cap changes, restarted the full gate. The live comparison predates final hardening of the
wake boundary when there is no open segment and omission of session input if release races
startup. Those paths were not timed. No deployment or physical microphone validation.

With `REACHY_MINI_SKIP_DOTENV=1` and the virtual environment active:

- `pytest tests/test_hybrid_runtime.py tests/test_openai_live.py -k 'webrtc_prewarm or prewarm_waits_for_second_look or prewarm_skips_trusted or prewarmed_context_longer' -q`
  passed seven tests. Loading the two original runtime modules from `0d2e29f2` in memory
  reproduced two failures for early text delivery and the held session input race.
- `ruff check . --fix && ruff format . && mypy --pretty --show-error-codes` passed (209 files).
- Repeated the three parallel pytest commands under [Local checks](#local-checks-on-2027-01-01).
  The groups passed 457, 983 and 2,561 tests (4,001 total), with the same four opt-in skips
  and 13 warnings. `git diff --check` passed.

2027-01-02 privacy decision. Early room text is opt-in. Confirmed local commands keep prior
room speech local by default. Instructions, memory and tool names already travel in the
confirmed session setup. No timing evidence supports moving late identity or routing notes.

## Silent openings

2027-01-02 · Local comparison only. Keep the existing endpoint and prewarm boundaries.
Give a silent first request to Luna once, then render the result locally if Live still
doesn't speak. Accept fewer silent turns only with no extra overlap on continuations
and no repeated tool actions. The rollback is `HYBRID_WEBRTC_SILENCE_RECOVERY=0`.
See [the provider contract](../features/openai-live-provider.md#silent-openings).
No added dependency. The pilot had a local reply at 10.03 s when synthesis started
after Live's grace period, so the two now run together.

### Matched synthetic comparison

Two simultaneous processes ran the same temporary harness with recovery off and on,
five sessions per process, early room text off. Each used HybridRuntime, GPT-Live 1.2
over WebRTC with generated video, long synthetic instructions and room text, and Luna
with two inert tools returning 21 °C or three parcels. Real clip timing and VAD, preset
local transcripts and no household media. Each arm ran 120 complete requests, half
capped, half direct, split evenly by English/Spanish and chat/tool. Each noise condition
had 40 requests. The TV was synthetic speech at −31 dBFS, babble used six voices
at −41 dBFS each and pink noise was −43 dBFS. Separately ran 12 capped continuations
at two levels and 12 incomplete commands. These used scripted seed text independent
of the clip audio. This tests the handover, not local recognition accuracy.

Measure first emitted voice from handover, excluding the wake cue, observing 11 s.
Percentiles include voiced trials only. Review separated bursts for repeated answers
and check logged fake tool names and counts. This cannot detect every late reply,
physical echo, playback failure or speech cut short. The live comparison predates
the last changes to bind delegation ownership at scheduling, give normal delegations
the same incomplete-request guidance, mute local playback on the uplink, and cover
empty or failed voice paths. Those changes received offline tests.

| Requests per arm | Off median / p90 (s) | On median / p90 (s) | Silent off → on at 10 and 11 s | Local voice on |
|---|---|---|---|---|
| All 120 | 3.67 / 4.76 | 4.30 / 6.32 | 26 → 0 | 20 |
| Capped 60 | 3.32 / 5.67 | 4.35 / 6.39 | 13 → 0 | 9 |
| Direct 60 | 4.15 / 4.64 | 4.27 / 5.68 | 13 → 0 | 11 |
| TV 40 | 4.34 / 6.06 | 5.71 / 7.39 | 24 → 0 | 20 |
| Babble 40 | 3.07 / 4.73 | 3.42 / 4.51 | 1 → 0 | 0 |
| Pink noise 40 | 3.80 / 4.70 | 3.92 / 4.66 | 1 → 0 | 0 |
| English chat 30 | 2.98 / 4.21 | 3.99 / 6.06 | 7 → 0 | 8 |
| Spanish chat 30 | 3.09 / 4.15 | 3.70 / 5.61 | 6 → 0 | 6 |
| English tool 30 | 4.46 / 6.40 | 4.57 / 6.34 | 6 → 0 | 3 |
| Spanish tool 30 | 3.85 / 5.22 | 4.37 / 6.12 | 7 → 0 | 3 |

On the 94 voiced pairs the median rose from 3.67 to 4.00 s and p90 from 4.76 to
4.98 s. Luna ran 73 → 117 times across all 120. Missed tools fell from 12 to 0
of 60. No wrong or repeated tool, double answer evident in separated bursts, or
mixed local and Live playback observed. Keep recovery on for reliability despite
the added time and backend cost. Next measure how often a Live lead-in fails to
deliver the result, and whether waiting a little longer on clean audio saves Luna calls.

Both arms spoke over 0/12 continuations (median / p90 5.97 / 6.14 → 5.91 / 6.05 s).
In 8/12 recovery trials Luna started before the scripted audio ended. A gap between
transcript deltas can look like the end, so the final words may be missing even
when playback waits. Both arms asked for clarification on 12/12 incomplete commands
without calling a tool (3.96 / 4.07 → 4.55 / 4.91 s). No silent cases remained in
the recovery arm across 144 trials. Including pilots, 320 synthetic sessions cost
an estimated $5.00 for WebRTC plus Luna, about $5.4 total at repository rates.
No account billing check, robot test or deployment.

### Recovery checks on 2027-01-02

With `REACHY_MINI_SKIP_DOTENV=1`, the following passed.

- `pytest tests/test_openai_live.py tests/test_local_speech.py -q -k 'opening or webrtc_prewarm or offline_reply or during_recovery'` passed 13 tests.
- `ruff check . --fix && ruff format . && mypy --pretty --show-error-codes` passed (209 source files).
- The three [full pytest groups](#local-checks-on-2027-01-01) passed 457, 993 and 2,562 tests
  (4,012 passed, four opt-in skips and 13 warnings).
- In-process assertions checked both flags at startup, after overrides and after removing
  overrides with `refresh_runtime_config_from_env()`. `git diff --check` passed.
