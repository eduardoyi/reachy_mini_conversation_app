# Reduce response latency

2026-12-04 · Implemented and verified locally · Issue #628

Find a removable wait in conversation and action execution, measure it locally, then review the changes and run the full gate. Keep privacy boundaries, cancellation, action ordering and motion limits intact. Accept an improvement when a repeatable comparison shows lower latency and regression tests pass. Document results in the affected feature guides. End-to-end speed depends on the provider, network and robot and requires a separate timed device run.

## Local measurements on 2026-12-04

- Hugging Face overlapping replies, seven fake-provider runs. Median time from queuing the active reply's completion to sending the rejected request again fell from 501.399 ms to 0.067 ms. Review found a late rejection could also lose the request. Regression tests exercise both event orders and a missing completion event. Unknown active replies keep their backoff.
- Continuous transcript activation, 5,000 local calls with a full 20-second, 16 kHz ring in 1,000 chunks. Reading activation context fell from 81.1 to 2.0 microseconds per call. The snapshot strategy still sees the recorded samples.
- Home weather by name, two sequential fake-HTTP tool calls. The second call skips its geocoder request and gets a fresh forecast. Changing home configuration triggers a new lookup. Concurrent first calls can both resolve the home name.

Live verification remains open. On the robot, use the same provider and microphone for both revisions, repeat the same spoken requests, and compare end-of-speech to first audible reply and action completion. Report typical and slow turns separately.

## Verification

- `pytest tests/test_huggingface_realtime.py tests/test_weather.py tests/test_hybrid_runtime.py -q` passed all 294 focused tests.
- `ruff check . --fix && ruff format . && mypy --pretty --show-error-codes && pytest tests/ -v` passed. Ruff left all files unchanged, mypy checked 199 source files, and pytest reported 3,681 passed, four skipped and two warnings. The skips cover the optional wake simulator, native speaker, SDK flush and Gemini audio chunk smoke tests.
- `git diff --check` passed. No live provider or robot timing was taken.
