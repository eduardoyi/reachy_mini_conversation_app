"""Put Reachy to sleep after a long stretch with nobody talking to him, to spare his motors.

Holding the head up keeps the motors under load all day. After ``REST_AFTER_IDLE_MINUTES`` (30 by default)
with no wake, no conversation, no quick command, no game and no call, he goes to sleep exactly as when told
to: the sleep pose, and only his name or an antenna wakes him. Waking him any way (name, antenna, phone)
starts the count again.
"""

from __future__ import annotations
import time
import logging
import threading
from typing import Any, Callable


logger = logging.getLogger(__name__)

POLL_S = 5.0


class RestTimer:
    """Watch for a long idle stretch and call ``go_to_sleep`` once it passes; one daemon thread."""

    def __init__(
        self,
        idle_s: float,
        *,
        runtime: Any,  # HybridRuntime: mode and last_transition_at
        movement_manager: Any,  # MovementManager: sleeping
        go_to_sleep: Callable[[], None],
        busy: Callable[[], bool] = lambda: False,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Sleep after ``idle_s`` seconds idle; ``busy`` adds other things that keep him up (a game, a call)."""
        self._idle_s = idle_s
        self._runtime = runtime
        self._movement = movement_manager
        self._go_to_sleep = go_to_sleep
        self._busy = busy
        self._clock = clock
        self._last_engaged = clock()
        self._stop = threading.Event()

    def check(self) -> bool:
        """Sleep if idle long enough; return whether he was just put to sleep."""
        from reachy_mini_conversation_app.hybrid_runtime import RuntimeMode

        now = self._clock()
        try:
            engaged = (
                self._movement.sleeping  # asleep already: the count starts once he wakes
                or self._runtime.mode is not RuntimeMode.LOCAL_AMBIENT
                or self._busy()
            )
        except Exception as error:  # a broken check must not put him to sleep mid-game
            logger.warning("Rest timer check failed: %s", type(error).__name__)
            engaged = True
        if engaged:
            self._last_engaged = now
            return False
        # A quick command can start and end between two polls; its transitions still count.
        self._last_engaged = max(self._last_engaged, self._runtime.last_transition_at)
        idle = now - self._last_engaged
        if idle < self._idle_s:
            return False
        logger.info("Nobody has talked to Reachy for %.0f minutes; going to sleep to rest his motors", idle / 60.0)
        self._last_engaged = now
        try:
            self._go_to_sleep()
        except Exception as error:
            logger.error("Rest timer could not put Reachy to sleep: %s", error)
        return True

    def start(self) -> None:
        """Start polling on a daemon thread."""
        logger.info("Reachy rests after %.0f idle minutes", self._idle_s / 60.0)
        threading.Thread(target=self._run, name="rest-timer", daemon=True).start()

    def stop(self) -> None:
        """Stop polling."""
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(POLL_S):
            self.check()
