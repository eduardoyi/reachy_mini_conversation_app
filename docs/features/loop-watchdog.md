# Feature: Event-loop watchdog

- Status: `in-progress` (built 2026-12-01 after a 10-minute freeze; deployed to the Mac mini)
- Last updated: 2026-12-01

## Overview

Reachy's conversation, listening, games, screens and background watchers all share one asyncio loop. On
2026-12-01 at 13:22 one task on it spun without yielding for 10 minutes: he stopped listening, a story did not start
and the plane cards stopped, until a restart. A `sample` of the process showed only that a task was stepping
endlessly through already-finished futures, not which one. The watchdog makes the next freeze name its cause.

## Behavior

- A daemon thread (`loop-watchdog`) asks the loop for a heartbeat every 2 s (`call_soon_threadsafe`).
- When no heartbeat has been answered for 30 s (`STALL_S`), it logs one ERROR, "Event loop blocked for N s; its
  thread is running:", with the Python stack of the loop's thread: the coroutine that will not let go, down to the
  line. One report per stall.
- When the loop turns again it logs a WARNING with how long the stall lasted.
- Stacks carry file names, line numbers and source lines only, never variable values, so no conversation content
  reaches the log.
- Always on; it costs one tiny callback every 2 s.

## Architecture and integration

- `loop_watchdog.py`: `watch_event_loop(stall_s, beat_s)` runs as one of `LocalStream`'s background tasks
  (`main.run`), records the loop thread's id, starts the thread and waits until cancelled, then stops the thread.
- Reading another thread's stack uses `sys._current_frames()`, which CPython provides for exactly this.

## Constraints and gotchas

- It reports a blocked loop, not a slow await: a coroutine waiting on the network for minutes is fine.
- A freeze that holds the GIL in C code without returning would also stop the watchdog thread; the 2026-12-01
  freeze was Python code, which releases the GIL regularly.

## Tests

| Test file | Covers |
|-----------|--------|
| `tests/test_loop_watchdog.py` | A stall past the limit is logged once with the blocking function in the stack, then its length when the loop turns again; short steps log nothing |

Commands run 2026-12-01: `pytest tests/test_loop_watchdog.py -q` (2 passed) and the full gate.
