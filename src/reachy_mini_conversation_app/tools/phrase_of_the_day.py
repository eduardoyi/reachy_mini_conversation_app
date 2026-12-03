import logging
from typing import Any
from datetime import date

from reachy_mini_conversation_app.morning_page import phrase_for
from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies


logger = logging.getLogger(__name__)


class PhraseOfTheDay(Tool):
    """Today's phrase of the day, the same one the morning page on the e-ink screen shows."""

    name = "phrase_of_the_day"
    description = (
        "Get today's phrase of the day (frase del día), the one on the morning screen, in Spanish and Italian. "
        "Call this whenever someone asks for the phrase of the day; never make one up. Say the Spanish, then the "
        "Italian."
    )
    parameters_schema = {"type": "object", "properties": {}, "required": []}

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> dict[str, Any]:
        """Return today's phrase in Spanish and Italian."""
        logger.info("Tool call: phrase_of_the_day")
        phrase = phrase_for(date.today())
        return {"spanish": phrase.spanish, "italian": phrase.italian}
