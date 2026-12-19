"""Bounded in-memory recap of recent turns, used to continue after a provider ends a session."""

from collections import deque


RECAP_MAX_TURNS = 12
# The recap of a conversation that just closed, on top of LOCAL_CONTEXT_MAX_CHARS for the room transcript.
RESUMED_RECAP_MAX_CHARS = 2_000
# A full-duplex provider says "aha" while someone talks, so one long story takes many turns.
RESUMED_RECAP_MAX_TURNS = 40
_MAX_TURN_CHARS = 4_000
_MIN_CUT_TURN_CHARS = 40
RECAP_HEADER = (
    "The previous live session ended automatically (a provider time limit), and this is a new session "
    "continuing the same conversation. Do not greet the user or reintroduce yourself; wait for the user "
    "and continue naturally. Recent turns, oldest first (transcripts may be imperfect):"
)
# Reachy closed the conversation (people seemed to talk among themselves, or the follow-up window ended) and was
# called again soon after: the new session picks up where that one left off.
RESUMED_HEADER = (
    "You were talking with the household a moment ago; that conversation closed and they have called you "
    "again, so this continues it. Do not greet them or reintroduce yourself, and remember what was said. "
    "Recent turns of that conversation, oldest first (transcripts may be imperfect):"
)
_SPEAKER_LABELS = {"user": "User", "assistant": "You"}


class ConversationRecap:
    """Keep the last few transcript turns in memory only; never logged or persisted."""

    def __init__(self, max_turns: int = RECAP_MAX_TURNS) -> None:
        """Start with no turns."""
        self._turns: deque[tuple[str, str]] = deque(maxlen=max_turns)

    def observe(self, role: str, text: str, final: bool, *, spaced: bool = False) -> None:
        """Merge one transcript event into the current turn for that role.

        User partials can be revised, so only final user text is kept. Providers may
        send cumulative text or deltas, so a chunk that extends the current turn
        replaces it, and anything else is appended. ``spaced`` pieces are deltas that carry their
        own spacing (" bar", "ca"), so they are joined exactly as sent.
        """
        if role not in _SPEAKER_LABELS or (role == "user" and not final):
            return
        chunk = " ".join(text.split())
        if not chunk or chunk.startswith("[error]"):
            return
        if not self._turns or self._turns[-1][0] != role:
            self._turns.append((role, chunk[-_MAX_TURN_CHARS:]))
            return
        current = self._turns[-1][1]
        if spaced:
            merged = current + (" " if text[0].isspace() else "") + chunk
        elif chunk.startswith(current):
            merged = chunk
        elif current.endswith(chunk):
            merged = current
        else:
            merged = current + ("" if chunk[0] in ".,!?;:" else " ") + chunk
        self._turns[-1] = (role, merged[-_MAX_TURN_CHARS:])

    def clear(self) -> None:
        """Forget all turns."""
        self._turns.clear()

    def render(self, max_chars: int, header: str = RECAP_HEADER) -> str:
        """Return ``header`` plus the most recent turns that fit within ``max_chars``.

        The oldest turn that only partly fits keeps its end, the part the next words most likely refer to.
        """
        if not self._turns or max_chars <= len(header):
            return ""
        lines: list[str] = []
        budget = max_chars - len(header)
        for role, text in reversed(self._turns):
            label = f"\n{_SPEAKER_LABELS[role]}: "
            line = label + text
            if len(line) > budget:
                kept = budget - len(label) - 1
                if kept > 0 and (not lines or kept >= _MIN_CUT_TURN_CHARS):
                    lines.append(f"{label}…{text[-kept:]}")
                break
            lines.append(line)
            budget -= len(line)
        body = "".join(reversed(lines))
        return header + body if body else ""
