"""Write down what blocks Reachy's event loop when it stops turning.

A thread asks the loop for a heartbeat every couple of seconds. When none has been answered for STALL_S, the stack
of the loop's thread is logged once (it shows the coroutine that will not let go), and how long the stall lasted
when the loop turns again. Stacks carry code locations and source lines only, never variable values.
"""

import sys
import time
import asyncio
import logging
import threading
import traceback


logger = logging.getLogger(__name__)

# Nothing on the loop should hold it for seconds; 30 s is a hang, not a slow step (2026-12-01: 10 minutes frozen).
STALL_S = 30.0
BEAT_S = 2.0


async def watch_event_loop(stall_s: float = STALL_S, beat_s: float = BEAT_S) -> None:
    """Watch the running loop from a thread until cancelled."""
    loop = asyncio.get_running_loop()
    stop = threading.Event()
    thread = threading.Thread(
        target=_watch,
        args=(loop, threading.get_ident(), stop, stall_s, beat_s),
        name="loop-watchdog",
        daemon=True,
    )
    thread.start()
    try:
        await asyncio.Event().wait()
    finally:
        stop.set()


def _watch(
    loop: asyncio.AbstractEventLoop, loop_thread: int, stop: threading.Event, stall_s: float, beat_s: float
) -> None:
    answered = [time.monotonic()]  # written by the loop, read here

    def beat() -> None:
        answered[0] = time.monotonic()

    stalled_since: float | None = None
    while not stop.wait(beat_s):
        try:
            loop.call_soon_threadsafe(beat)
        except RuntimeError:  # the loop has closed
            return
        last = answered[0]
        if stalled_since is None and time.monotonic() - last >= stall_s:
            stalled_since = last
            frame = sys._current_frames().get(loop_thread)
            stack = "".join(traceback.format_stack(frame)) if frame is not None else "(no stack)\n"
            logger.error("Event loop blocked for %.0f s; its thread is running:\n%s", time.monotonic() - last, stack)
        elif stalled_since is not None and last > stalled_since:
            logger.warning("Event loop turning again after %.0f s blocked", last - stalled_since)
            stalled_since = None
