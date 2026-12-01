"""Tests for the wake archive: days kept past the clips' 14, and test days kept for good."""

from pathlib import Path
from datetime import date

from reachy_mini_conversation_app.wake_learning.archive import prune


def test_old_days_go_but_test_days_stay(tmp_path: Path) -> None:
    """After the keep period a day is deleted, clips and features, unless it is a test day."""
    for part in ("clips", "features"):
        for day in ("2026-01-01", "2026-01-02", "2026-05-01"):
            (tmp_path / part / day).mkdir(parents=True)
            (tmp_path / part / day / "x").write_bytes(b"x")

    prune(tmp_path, date(2026, 5, 2), keep={"2026-01-02"}, keep_days=30)

    for part in ("clips", "features"):
        assert sorted(path.name for path in (tmp_path / part).iterdir()) == ["2026-01-02", "2026-05-01"]
