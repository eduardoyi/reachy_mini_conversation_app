"""How many stories the kids may start: 3 before noon and 3 after (asked by Eduardo on 2026-12-02).

The kids were chaining "¿Otro cuento?" into an hour of stories (7 in a row on 2026-11-23). Each half of the day
allows ``PER_HALF`` stories started by the kids, by voice or by saying yes to another. A story Eduardo or Adriana
starts (their voice or face is checked) or one started from the admin app is not counted, and they may start one
past the limit. A story ended in its first ``COUNTS_AFTER_S`` of playing does not count. The stories told are kept
on disk, so a restart does not reset them.
"""

import json
import uuid
import logging
from typing import Any, Final, Callable
from pathlib import Path
from datetime import date, datetime, timedelta


logger = logging.getLogger(__name__)

PER_HALF: Final[int] = 3
NOON: Final[int] = 12
# A story ended this soon (playing seconds) was a false start, not a story told (2026-11-22: stopped after 28 s).
COUNTS_AFTER_S: Final[float] = 120.0
# Stories told longer ago than this are dropped from the file.
KEEP: Final[timedelta] = timedelta(days=2)


def _local_now() -> datetime:
    return datetime.now().astimezone()


class StoryLimit:
    """Counts the stories the kids started this morning or this afternoon, kept in ``path`` (None: memory only)."""

    def __init__(self, path: Path | None, now: Callable[[], datetime] = _local_now) -> None:
        """Read the stories told so far from ``path``; ``now`` is the local time."""
        self._path = path
        self._now = now
        self._told: dict[str, datetime] = {}
        if path is not None and path.is_file():
            try:
                saved = json.loads(path.read_text(encoding="utf-8"))
                self._told = {stamp: datetime.fromisoformat(at) for stamp, at in saved.get("told", {}).items()}
            except (OSError, ValueError, AttributeError) as error:
                logger.warning("Stories told not read: %s", type(error).__name__)

    @staticmethod
    def _half(at: datetime) -> tuple[date, bool]:
        return at.date(), at.hour < NOON

    def morning(self) -> bool:
        """Whether it is before noon now."""
        return self._now().hour < NOON

    def told(self) -> int:
        """How many stories the kids started in this half of the day."""
        half = self._half(self._now())
        return sum(1 for at in self._told.values() if self._half(at.astimezone()) == half)

    def left(self) -> int:
        """How many more the kids may start in this half of the day."""
        return max(0, PER_HALF - self.told())

    def count(self, key: str) -> str:
        """Count a story the kids started now; return its stamp, to take it back if it ends early."""
        stamp = uuid.uuid4().hex[:12]
        now = self._now()
        self._told = {each: at for each, at in self._told.items() if now - at < KEEP}
        self._told[stamp] = now
        self._save()
        logger.info("Story counted: %s (%d of %d this %s)", key, self.told(), PER_HALF, self._half_name())
        return stamp

    def uncount(self, stamp: str) -> None:
        """Take back a story that ended before it really started."""
        if self._told.pop(stamp, None) is not None:
            self._save()
            logger.info(
                "Story not counted: it ended early (%d of %d this %s)", self.told(), PER_HALF, self._half_name()
            )

    def status(self) -> dict[str, Any]:
        """Return what the admin app shows: stories told this half of the day, the limit, and which half it is."""
        return {"told": self.told(), "max": PER_HALF, "morning": self.morning()}

    def _half_name(self) -> str:
        return "morning" if self.morning() else "afternoon"

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            told = {stamp: at.isoformat() for stamp, at in self._told.items()}
            self._path.write_text(json.dumps({"told": told}), encoding="utf-8")
        except OSError as error:
            logger.warning("Stories told not saved: %s", type(error).__name__)
