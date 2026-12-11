from datetime import date, datetime
from unittest.mock import MagicMock

import pytest

from reachy_mini_conversation_app import morning_page
from reachy_mini_conversation_app.tools import phrase_of_the_day
from reachy_mini_conversation_app.morning_page import MorningPage
from reachy_mini_conversation_app.tools.core_tools import ToolDependencies
from reachy_mini_conversation_app.tools.phrase_of_the_day import PhraseOfTheDay


class _December3(date):
    @classmethod
    def today(cls) -> "_December3":
        return cls(2026, 12, 3)


@pytest.mark.asyncio
async def test_reachy_says_the_phrase_the_morning_screen_shows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Asked on a given day, the tool gives the Spanish and Italian the morning page drew that day."""
    shown = MagicMock(return_value=b"png")
    monkeypatch.setattr(morning_page, "render_morning_page", shown)
    monkeypatch.setattr(phrase_of_the_day, "date", _December3)
    display = MagicMock()
    display.drawing.side_effect = morning_page.DrawingError("offline")
    await MorningPage(display, None, now=lambda: datetime(2026, 12, 3, 8, 0), privacy_on=lambda: False).check()

    said = await PhraseOfTheDay()(ToolDependencies(reachy_mini=MagicMock(), movement_manager=MagicMock()))

    assert said["spanish"] == shown.call_args.args[2]
    assert said["italian"] == shown.call_args.args[3]
    assert "slowly" in said["how_to_say"] and "y en italiano se dice:" in said["how_to_say"]
