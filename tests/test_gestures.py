"""Speech gestures: sentences cut from Gemini's transcript pieces, timed to the audio, dropped when they must be."""

import asyncio
from typing import Any
from unittest.mock import MagicMock

import numpy as np
import pytest

from reachy_mini_conversation_app import gestures as gestures_module
from reachy_mini_conversation_app.config import config
from reachy_mini_conversation_app.gestures import MAX_GESTURE_S, GestureMove, SpeechGestures


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class _Move:
    def __init__(self, name: str) -> None:
        self.emotion_name = name
        self.duration = 2.0
        self.probability = 0.9


class _Library:
    """Gives every sentence a gesture named after it, unless told the sentence gets none."""

    def __init__(self, none_for: tuple[str, ...] = ()) -> None:
        self.sentences: list[str] = []
        self._none_for = none_for

    def match(self, text: str, kind: str) -> _Move | None:
        assert kind == "say"
        self.sentences.append(text)
        return None if text in self._none_for else _Move(text)


@pytest.fixture(autouse=True)
def enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Switch gestures on; the test environment has them off."""
    monkeypatch.setattr(config, "GESTURES_ENABLED", True)
    monkeypatch.setattr(config, "GESTURES_REACT_ENABLED", True)


def _speech(library: _Library, clock: _Clock, **kwargs: Any) -> tuple[SpeechGestures, MagicMock]:
    manager = MagicMock()
    speech = SpeechGestures(manager, library=lambda: library, load=MagicMock(), clock=clock, **kwargs)
    return speech, manager


def _delays(speech: SpeechGestures) -> list[float]:
    loop = asyncio.get_running_loop()
    return [round(timer.when() - loop.time(), 1) for timer in speech._timers if not timer.cancelled()]


@pytest.mark.asyncio
async def test_sentences_are_cut_from_pieces_and_placed_in_the_audio() -> None:
    """Each finished sentence gets its gesture when its audio plays, not when its text arrives."""
    library, clock = _Library(), _Clock()
    speech, _ = _speech(library, clock)

    speech.audio(24000 * 4, 24000)  # four seconds of voice queued
    speech.said("¡Hola, ")
    assert library.sentences == []  # not finished yet
    speech.said("Enzo! Qué ")
    assert library.sentences == ["¡Hola, Enzo!"]
    # "¡Hola, " (7 characters, half a second at 14 a second) began half a second before the queued audio ends.
    assert _delays(speech) == [3.5]

    # "Qué bonito." plays 0.9 s after "¡Hola, Enzo!" began, inside its 2-second gesture: no second gesture.
    speech.said("bonito. ")
    assert library.sentences == ["¡Hola, Enzo!"]
    # The next sentence comes with the next four seconds of audio, after the first gesture.
    speech.audio(24000 * 4, 24000)
    speech.said("Te quiero mucho, de verdad.")
    assert library.sentences == ["¡Hola, Enzo!", "Te quiero mucho, de verdad."]
    assert _delays(speech) == [3.5, 6.1]


@pytest.mark.asyncio
async def test_a_reply_without_a_full_stop_still_gestures_when_it_ends() -> None:
    """The last sentence gestures at the end of the reply, full stop or not."""
    library, clock = _Library(), _Clock()
    speech, _ = _speech(library, clock)
    speech.audio(24000, 24000)
    speech.said("Claro que sí")
    speech.turn_complete()
    assert library.sentences == ["Claro que sí"]


@pytest.mark.asyncio
async def test_one_gesture_at_a_time() -> None:
    """A sentence that starts while the last gesture still plays gets none."""
    library, clock = _Library(), _Clock()
    speech, _ = _speech(library, clock)
    speech.audio(24000 * 10, 24000)
    speech.said("Sí. ")  # starts its 2-second gesture
    speech.said("No. ")  # a quarter of a second later
    assert library.sentences == ["Sí."]

    # A sentence with no gesture leaves the way clear.
    library2 = _Library(none_for=("Hmm.",))
    speech2, _ = _speech(library2, clock)
    speech2.audio(24000 * 10, 24000)
    speech2.said("Hmm. ")
    speech2.said("Vale. ")
    assert library2.sentences == ["Hmm.", "Vale."]
    assert len(_delays(speech2)) == 1


@pytest.mark.asyncio
async def test_gestures_play_through_the_movement_manager() -> None:
    """A due gesture goes to the movement manager."""
    library, clock = _Library(), _Clock()
    speech, manager = _speech(library, clock)
    speech.said("¡Vamos!")  # no audio queued: plays now
    await asyncio.sleep(0.01)
    manager.play_gesture.assert_called_once()
    assert manager.play_gesture.call_args.args[0].emotion_name == "¡Vamos!"


@pytest.mark.asyncio
async def test_interruption_drops_waiting_gestures_and_the_unfinished_sentence() -> None:
    """An interruption drops what is waiting, text and gestures."""
    library, clock = _Library(), _Clock()
    speech, manager = _speech(library, clock)
    speech.audio(24000 * 5, 24000)
    speech.said("Había una vez. Un")
    assert len(_delays(speech)) == 1

    speech.cancel()
    assert _delays(speech) == []
    manager.cancel_gesture.assert_called_once()
    clock.now += 10
    speech.reply_finished()
    assert library.sentences == ["Había una vez."]  # " Un" was forgotten


@pytest.mark.asyncio
async def test_a_tool_moving_the_head_silences_the_rest_of_the_turn() -> None:
    """Only tools that move the head stop gestures, until the turn ends."""
    library, clock = _Library(), _Clock()
    speech, manager = _speech(library, clock)
    speech.tool_call("home_lights")  # does not move the head
    speech.said("Listo. ")
    assert library.sentences == ["Listo."]

    clock.now += 10
    speech.tool_call("dance")
    manager.cancel_gesture.assert_called_once()
    speech.said("¡A bailar! ")
    assert library.sentences == ["Listo."]

    speech.turn_complete()
    clock.now += 10
    speech.said("¿Otra vez? ")
    assert library.sentences == ["Listo.", "¿Otra vez?"]


@pytest.mark.asyncio
async def test_no_gestures_when_off_paused_or_not_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Off, paused or before the model loads, nothing gestures; the model loads after the reply."""
    clock = _Clock()
    library = _Library()
    paused, _ = _speech(library, clock, paused=lambda: True)
    paused.said("Hola. ")
    assert library.sentences == []

    load = MagicMock()
    unloaded = SpeechGestures(MagicMock(), library=lambda: None, load=load, clock=clock)
    unloaded.said("Hola. ")
    unloaded.turn_complete()
    await asyncio.sleep(0.6)
    load.assert_called_once()  # loads after the reply has played

    monkeypatch.setattr(config, "GESTURES_ENABLED", False)
    off, _ = _speech(library, clock)
    off.said("Hola. ")
    assert library.sentences == []


@pytest.mark.asyncio
async def test_text_arriving_after_its_audio_played_gets_no_gesture() -> None:
    """A gesture for a sentence already spoken would come too late."""
    library, clock = _Library(), _Clock()
    speech, _ = _speech(library, clock)
    speech.audio(24000, 24000)
    speech.said("Hola")
    clock.now += 30
    speech.said(". ")
    assert library.sentences == []


def test_gesture_moves_stop_at_three_seconds_and_slow_down() -> None:
    """A long recorded emotion is cut to MAX_GESTURE_S and eases to a stop instead of freezing."""
    recorded = MagicMock()
    recorded.duration = 6.0
    recorded.evaluate.side_effect = lambda t: (np.eye(4), np.array([t, t]), 0.0)
    library = MagicMock()
    library.get.return_value = recorded
    move = GestureMove("amazed1", library)
    assert move.duration == MAX_GESTURE_S
    _, antennas_end, _ = move.evaluate(MAX_GESTURE_S)
    _, antennas_late, _ = move.evaluate(MAX_GESTURE_S + 1)
    assert antennas_end[0] == pytest.approx(antennas_late[0])  # held, not running on
    assert antennas_end[0] < MAX_GESTURE_S  # slowed down before the cut


def test_thresholds_cover_every_level() -> None:
    """Every configurable level has a threshold."""
    from reachy_mini_conversation_app.config import GESTURES_LEVELS

    assert set(gestures_module.LEVEL_THRESHOLDS) == set(GESTURES_LEVELS)


class _ReactLibrary:
    """Reacts to every turn with the gesture it is told."""

    def __init__(self, gesture: str) -> None:
        self.gesture = gesture
        self.turns: list[str] = []

    def match(self, text: str, kind: str) -> _Move:
        assert kind == "react"
        self.turns.append(text)
        return _Move(self.gesture)


@pytest.mark.asyncio
async def test_reachy_reacts_once_the_persons_turn_is_in() -> None:
    """The finished transcript gets a reaction, played at once, and only one per turn."""
    library, clock = _ReactLibrary("laughing2"), _Clock()
    speech, manager = _speech(library, clock)  # type: ignore[arg-type]
    speech.heard("¿Te gusta ")
    assert library.turns == []
    speech.heard("mi cabello?", finished=True)
    assert library.turns == ["¿Te gusta mi cabello?"]
    await asyncio.sleep(0.01)
    assert manager.play_gesture.call_args.args[0].emotion_name == "laughing2"

    speech.heard(" más", finished=True)
    assert library.turns == ["¿Te gusta mi cabello?"]
    speech.turn_complete()
    clock.now += 10
    speech.heard("Gracias.", finished=True)
    assert library.turns[-1] == "Gracias."


@pytest.mark.asyncio
async def test_a_reaction_comes_before_the_answer_or_not_at_all() -> None:
    """With no finished transcript, the answer's first audio triggers it; once he is talking, nothing."""
    library, clock = _ReactLibrary("welcoming2"), _Clock()
    speech, _ = _speech(library, clock)  # type: ignore[arg-type]
    speech.heard("Hola")
    speech.audio(24000, 24000)
    assert library.turns == ["Hola"]

    late, _ = _speech(library, clock)  # type: ignore[arg-type]
    late.audio(24000, 24000)  # already answering
    late.heard("Hola otra vez", finished=True)
    assert library.turns == ["Hola"]


@pytest.mark.asyncio
async def test_mishearings_get_no_reaction() -> None:
    """A foreign script, or a negative reaction to fewer than three words, is skipped."""
    clock = _Clock()
    korean = _ReactLibrary("irritated1")
    speech, manager = _speech(korean, clock)  # type: ignore[arg-type]
    speech.heard("귀찮지. 불 끄는 거 싫지.", finished=True)
    assert korean.turns == []

    speech.cancel()
    speech.heard("emergência", finished=True)
    assert korean.turns == ["emergência"]
    await asyncio.sleep(0.01)
    manager.play_gesture.assert_not_called()

    speech.cancel()
    speech.heard("No puedo. No puedo.", finished=True)
    await asyncio.sleep(0.01)
    manager.play_gesture.assert_called_once()


@pytest.mark.asyncio
async def test_reactions_can_be_switched_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """GESTURES_REACT_ENABLED=0 keeps gestures on what Reachy says only."""
    monkeypatch.setattr(config, "GESTURES_REACT_ENABLED", False)
    library, clock = _ReactLibrary("welcoming2"), _Clock()
    speech, _ = _speech(library, clock)  # type: ignore[arg-type]
    speech.heard("Hola", finished=True)
    assert library.turns == []
