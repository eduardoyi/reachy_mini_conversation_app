import time
import asyncio
import logging
from typing import Any, Final

from reachy_mini_conversation_app.config import config
from reachy_mini_conversation_app.claude_code import READY, TITLE, FINISHED, QUESTION, STORY_TITLE
from reachy_mini_conversation_app.quick_commands import CALLER_CHECK_S, CALLER_CHECK_INTERVAL_S
from reachy_mini_conversation_app.whatsapp_calls import allowed_person_in_front
from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies


logger = logging.getLogger(__name__)

# A deploy goes ahead only when confirmed within this long of Reachy asking about that same change.
CONFIRM_WINDOW_S: Final[float] = 120.0


class ClaudeCode(Tool):
    """Ask Claude to change Reachy himself, answer Claude, hear how it is going, and deploy finished changes."""

    name = "claude_code"
    description = (
        "The only way to change yourself (how you work, what you say or show: screens and cards, games, stories, "
        "voice, skills, bugs): Claude, a coding assistant, makes the change on the computer you run on. Never "
        "say you changed something about yourself unless this tool reported it deployed. Only Eduardo or "
        "Adriana may use it (their voice or the camera is checked; kids "
        "cannot). action 'request': they ask for something to add, fix or improve in you; pass their words "
        "verbatim, plus a short note on what was going on if it helps ('that game' -> which game). "
        "'story': they ask for a new story to be made for your story mode (not to hear one you already have); "
        "pass their words verbatim; Claude may ask questions first (which story, how to soften it), and you will "
        "read them out. 'answer': they answer a question Claude asked. 'status': how the changes are going. "
        "'deploy': put a finished change live; call it first without confirmed, ask them to confirm the change "
        "it names, and call again with confirmed=true only after a clear yes. Deploying restarts you."
    )
    parameters_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["request", "story", "answer", "status", "deploy"]},
            "text": {"type": "string", "description": "request/story/answer: the person's words, verbatim."},
            "context": {"type": "string", "description": "request/story: what was going on, in one sentence."},
            "which": {"type": "string", "description": "answer/deploy: words naming the change, if several."},
            "confirmed": {"type": "boolean", "description": "deploy: true only after they confirmed."},
            "language": {"type": "string", "enum": ["en", "es", "it", "pt"], "description": "The language you speak."},
        },
        "required": ["action"],
    }

    def __init__(self) -> None:
        """Start with no deploy waiting for a yes."""
        self._confirming: tuple[str, float] | None = None

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> dict[str, Any]:
        """Check who is asking, then do the action."""
        link = deps.claude_code
        if link is None:
            return {"error": "Changing yourself is not set up."}
        action = str(kwargs.get("action") or "")
        logger.info("Tool call: claude_code action=%s", action)
        if action == "status":
            return _status(link)
        person = await allowed_person_in_front(
            deps.face_recognition,
            config.CLAUDE_CODE_PEOPLE,
            CALLER_CHECK_S,
            CALLER_CHECK_INTERVAL_S,
            voice=deps.voice_identity,
        )
        if person is None:
            logger.info("claude_code refused: no allowed person heard or in front of the camera")
            return {
                "error": "Only Eduardo or Adriana can change you, and neither was recognized by voice or camera.",
                "instruction": (
                    "Say that only Mom or Dad can ask for changes to you, and that if it is one of them they should "
                    "look at you and ask again. Nothing was sent."
                ),
            }
        text = " ".join(str(kwargs.get("text") or "").split())
        which = str(kwargs.get("which") or "")
        if action in ("request", "story"):
            if not text:
                return {"error": "Pass what they asked for, verbatim, in text."}
            context, language = str(kwargs.get("context") or ""), str(kwargs.get("language") or "")
            story = action == "story"
            job = await asyncio.to_thread(link.request, text, context, person, language, story=story)
            if job is None:
                return {"error": "Claude could not be reached.", "instruction": "Say so briefly."}
            return {
                "status": "started",
                "note": "Say in a few words that Claude is on it"
                + (
                    ", may ask them a question or two first, and that a new story takes about half an hour"
                    if story
                    else ""
                )
                + " and you will tell them when it is ready. They can follow it in T3 on their phone.",
            }
        if action == "answer":
            if not text:
                return {"error": "Pass their answer, verbatim, in text."}
            job = await asyncio.to_thread(link.answer, text, person, which)
            if job is None:
                return {"error": "Claude is not waiting for an answer.", "instruction": "Say so briefly."}
            return {"status": "passed_on", "note": "Say briefly that you passed it on to Claude."}
        if action == "deploy":
            return await self._deploy(link, person, which, bool(kwargs.get("confirmed")))
        return {"error": f"Unknown action {action!r}."}

    async def _deploy(self, link: Any, person: str, which: str, confirmed: bool) -> dict[str, Any]:
        """Name the change and ask for a yes; deploy that same change on the confirmed call that follows."""
        asked, now = self._confirming, time.monotonic()
        if confirmed and asked is not None and now - asked[1] <= CONFIRM_WINDOW_S:
            self._confirming = None
            if await asyncio.to_thread(link.deploy, person, asked[0]) is None:
                return {"error": "That change could not be deployed.", "instruction": "Say so briefly."}
            return {
                "status": "deploying",
                "note": "Say that Claude is putting it live now and that you will restart in a few minutes, "
                "and that you'll say how it went when you are back.",
            }
        job = link.find(READY, which)
        if job is None:
            return {"error": "No change is ready to deploy.", "instruction": "Say so; offer to check the status."}
        self._confirming = (job.thread_id, now)
        return {
            "status": "needs_confirmation",
            "change": job.speak or job.title,
            "instruction": "Say in a few words which change this is and ask them to confirm deploying it; "
            "deploying restarts you for a minute. Call again with confirmed=true only after a clear yes.",
        }


def _status(link: Any) -> dict[str, Any]:
    jobs = [job for job in link.jobs() if job.state not in FINISHED or not job.announced]
    if not jobs:
        return {"status": "nothing", "note": "No changes are in progress."}
    return {
        "changes": [
            {
                "title": job.title.removeprefix(STORY_TITLE).removeprefix(TITLE),
                "kind": "story" if job.title.startswith(STORY_TITLE) else "change",
                "state": job.state,
                "last_news": job.speak,
            }
            for job in jobs[-5:]
        ],
        "note": f"States: working, needs_phone (Claude waits in T3 on the phone), {QUESTION} (answer by voice), "
        f"{READY} (can be deployed), done, deployed, failed. Summarize briefly; never read out links.",
    }
