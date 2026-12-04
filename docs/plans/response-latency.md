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
