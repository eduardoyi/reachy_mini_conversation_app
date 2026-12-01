"""Tests for the watchdog that writes down what blocks the event loop."""

import time
import asyncio
import logging

import pytest

from reachy_mini_conversation_app.loop_watchdog import watch_event_loop


def _hold_the_loop(seconds: float) -> None:
    time.sleep(seconds)  # a coroutine that never yields, like the one that froze Reachy on 2026-12-01


@pytest.mark.asyncio
async def test_a_blocked_loop_is_logged_once_with_the_blocking_code(caplog: pytest.LogCaptureFixture) -> None:
    """A stall longer than the limit logs the loop thread's stack once, then how long it lasted."""
    caplog.set_level(logging.WARNING, logger="reachy_mini_conversation_app.loop_watchdog")
    watchdog = asyncio.create_task(watch_event_loop(stall_s=0.3, beat_s=0.05))
    await asyncio.sleep(0.1)

    _hold_the_loop(0.8)
    await asyncio.sleep(0.3)
    watchdog.cancel()

    blocked = [record for record in caplog.records if "blocked for" in record.getMessage()]
    assert len(blocked) == 1 and "_hold_the_loop" in blocked[0].getMessage()
    assert any("turning again after" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_a_turning_loop_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    """Short steps never reach the limit."""
    caplog.set_level(logging.WARNING, logger="reachy_mini_conversation_app.loop_watchdog")
    watchdog = asyncio.create_task(watch_event_loop(stall_s=0.3, beat_s=0.05))
    for _ in range(10):
        _hold_the_loop(0.05)
        await asyncio.sleep(0.02)
    watchdog.cancel()

    assert not caplog.records
