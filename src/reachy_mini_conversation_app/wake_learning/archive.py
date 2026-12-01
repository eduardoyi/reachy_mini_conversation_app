"""Keep each listening day past the wake clips' 14 days, so test days stay fixed and training data adds up.

For each day the app recorded, ``wake-learning/archive/`` keeps:
- ``clips/<day>/events.jsonl``: the day's wake events, as the app wrote them (no transcripts);
- ``clips/<day>/*.wav``: only the clips the household answered about (agreed 2026-10-31: labelled clips may be
  kept past the purge); every other clip still goes after 14 days;
- ``features/<day>/*.f16``: the wake model's input features, not audio (about 150 MB a listening day).

The folder mirrors ``wake-clips/`` and ``wake-features/``, so an event's ``clip`` path works in either. Feature
files are hard links while the app still has the day, so keeping them costs nothing until the app deletes its copy.
"""

import os
import shutil
import logging
from typing import Final
from pathlib import Path
from datetime import date, timedelta

from reachy_mini_conversation_app.wake_clips import EVENTS_FILE, make_private_dir
from reachy_mini_conversation_app.wake_learning.feature_log import SUFFIX


logger = logging.getLogger(__name__)

# About 18 GB of features at 150 MB a day.
KEEP_DAYS: Final[int] = 120


def _keep(source: Path, target: Path) -> None:
    """Keep ``source`` at ``target``: a hard link when possible, else a copy."""
    if target.exists():
        if target.stat().st_ino == source.stat().st_ino:
            return
        target.unlink()
    make_private_dir(target.parent)
    try:
        os.link(source, target)
    except OSError:
        shutil.copy2(source, target)
    os.chmod(target, 0o600)


def archive_day(clips: Path, features: Path, archive: Path, day: str, answered_events: set[str]) -> None:
    """Keep ``day``'s events, the clips of ``answered_events`` (event ids) and its features under ``archive``."""
    events = clips / day / EVENTS_FILE
    if events.is_file():
        target = archive / "clips" / day / EVENTS_FILE
        make_private_dir(target.parent)
        shutil.copyfile(events, target)  # a copy: the app may still add notes to the day it is writing
        os.chmod(target, 0o600)
    for event_id in answered_events:
        if not event_id.startswith(f"{day}/"):
            continue
        clip = clips / f"{event_id}.wav"
        if clip.is_file():
            _keep(clip, archive / "clips" / day / clip.name)
    for run in (features / day).glob(f"*{SUFFIX}"):
        _keep(run, archive / "features" / day / run.name)


def prune(archive: Path, today: date, keep: set[str], keep_days: int = KEEP_DAYS) -> None:
    """Delete archived days older than ``keep_days``, except the days in ``keep`` (the test days)."""
    oldest = (today - timedelta(days=keep_days)).isoformat()
    for part in ("clips", "features"):
        for folder in (archive / part).glob("*"):
            if folder.is_dir() and folder.name < oldest and folder.name not in keep:
                shutil.rmtree(folder, ignore_errors=True)
                logger.info("Deleted archived wake %s from %s", part, folder.name)
