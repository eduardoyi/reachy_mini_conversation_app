"""Reachy goes to sleep after a long stretch with nobody talking to him."""

from __future__ import annotations
import math
from types import SimpleNamespace

from reachy_mini_conversation_app.rest_timer import RestTimer
from reachy_mini_conversation_app.hybrid_runtime import RuntimeMode


class Clock:
    """A clock the test moves by hand."""

    def __init__(self) -> None:
        """Start at an arbitrary time."""
        self.now = 1000.0

    def __call__(self) -> float:
        """Return the time now."""
        return self.now


def make(busy: bool = False) -> tuple[RestTimer, SimpleNamespace, SimpleNamespace, Clock, list[str]]:
    """Make a timer at 30 minutes, awake and with nobody around."""
    clock = Clock()
    runtime = SimpleNamespace(mode=RuntimeMode.LOCAL_AMBIENT, last_transition_at=-math.inf)
    movement = SimpleNamespace(sleeping=False)
    slept: list[str] = []
    flags = {"busy": busy}

    def go_to_sleep() -> None:
        slept.append("sleep")
        movement.sleeping = True

    timer = RestTimer(
        1800.0,
        runtime=runtime,
        movement_manager=movement,
        go_to_sleep=go_to_sleep,
        busy=lambda: flags["busy"],
        clock=clock,
    )
    timer.flags = flags  # type: ignore[attr-defined]
    return timer, runtime, movement, clock, slept


def test_sleeps_after_half_an_hour_idle() -> None:
    """Sleeps after half an hour idle."""
    timer, _, _, clock, slept = make()
    clock.now += 1799
    assert not timer.check()
    clock.now += 1
    assert timer.check()
    assert slept == ["sleep"]


def test_a_conversation_keeps_him_up_and_restarts_the_count() -> None:
    """A conversation keeps him up and restarts the count."""
    timer, runtime, _, clock, slept = make()
    clock.now += 1700
    runtime.mode = RuntimeMode.CLOUD_CONVERSATION
    assert not timer.check()
    clock.now += 3600  # a long conversation
    assert not timer.check()
    runtime.mode = RuntimeMode.LOCAL_AMBIENT
    clock.now += 1799
    assert not timer.check()
    clock.now += 1
    assert timer.check()
    assert slept == ["sleep"]


def test_a_quick_command_between_polls_restarts_the_count() -> None:
    """A quick command between polls restarts the count."""
    timer, runtime, _, clock, slept = make()
    clock.now += 1700
    runtime.last_transition_at = clock.now  # "what time is it", over before the next poll
    clock.now += 200
    assert not timer.check()
    clock.now += 1600
    assert timer.check()
    assert slept == ["sleep"]


def test_a_game_or_call_keeps_him_up() -> None:
    """A game or call keeps him up."""
    timer, _, _, clock, slept = make(busy=True)
    clock.now += 7200
    assert not timer.check()
    assert slept == []


def test_waking_him_restarts_the_count() -> None:
    """Waking him restarts the count."""
    timer, _, movement, clock, slept = make()
    movement.sleeping = True
    clock.now += 7200
    assert not timer.check()
    movement.sleeping = False  # woken from the phone, no conversation
    clock.now += 5
    assert not timer.check()
    clock.now += 1795
    assert timer.check()
    assert slept == ["sleep"]


def test_a_broken_check_keeps_him_up() -> None:
    """A broken check keeps him up."""
    timer, _, _, clock, slept = make()

    def broken() -> bool:
        raise RuntimeError("boom")

    timer._busy = broken
    clock.now += 7200
    assert not timer.check()
    assert slept == []
