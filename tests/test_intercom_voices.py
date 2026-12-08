"""The intercom's fun voices: they stream smoothly piece by piece and do what their names say."""

import numpy as np
import pytest

from reachy_mini_conversation_app.intercom_voices import NORMAL, VOICES, SAMPLE_RATE, Voice


def _hum(hertz: float, seconds: float = 1.0) -> np.ndarray:
    """Return a voice-like buzz: a fundamental with a few overtones, near full scale like the phone's auto-gain."""
    time_s = np.arange(int(SAMPLE_RATE * seconds)) / SAMPLE_RATE
    sound = sum(np.sin(2 * np.pi * hertz * n * time_s) / n for n in range(1, 5))
    return (sound / np.abs(sound).max() * 30_000).astype(np.int16)


def _pitch(sound: np.ndarray) -> float:
    """Return the fundamental, by autocorrelation over the middle of ``sound``."""
    middle = sound[len(sound) // 3 : len(sound) // 3 + 4096].astype(np.float64)
    correlation = np.correlate(middle, middle, "full")[len(middle) - 1 :]
    low, high = SAMPLE_RATE // 500, SAMPLE_RATE // 50
    return SAMPLE_RATE / (low + int(np.argmax(correlation[low:high])))


def _in_pieces(voice: Voice, sound: np.ndarray, size: int = 1600) -> np.ndarray:
    return np.concatenate([voice.process(sound[at : at + size]) for at in range(0, len(sound), size)])


def test_the_normal_voice_leaves_the_phone_alone() -> None:
    """Normal, or a name Reachy doesn't know (an older or newer phone), plays the voice untouched."""
    sound = _hum(200)
    for name in (NORMAL, "pirate"):
        voice = Voice(name)
        assert voice.name == NORMAL
        assert voice.process(sound) is sound and voice.tail().size == 0


@pytest.mark.parametrize("name", list(VOICES))
def test_a_voice_sounds_the_same_however_the_phone_cuts_it_up(name: str) -> None:
    """Pieces join without clicks: 100 ms pieces, odd-sized ones and the whole talk at once all come out alike."""
    sound = _hum(180)
    whole = Voice(name).process(sound)
    assert np.array_equal(_in_pieces(Voice(name), sound), whole)
    assert np.array_equal(_in_pieces(Voice(name), sound, size=333), whole)
    assert whole.dtype == np.int16 and len(whole) == len(sound)


@pytest.mark.parametrize(("name", "ratio"), [("mouse", 1.6), ("giant", 0.62), ("alien", 1.25)])
def test_the_mouse_squeaks_and_the_giant_booms(name: str, ratio: float) -> None:
    """The pitch moves by the voice's ratio and the talk keeps its length."""
    assert _pitch(Voice(name).process(_hum(200))) == pytest.approx(200 * ratio, rel=0.06)


def test_the_echo_rings_on_after_letting_go() -> None:
    """Its repeats play out once the talk ends, fading away."""
    voice = Voice("echo")
    voice.process(_hum(200, seconds=0.5))
    tail = voice.tail()
    assert len(tail) / SAMPLE_RATE == pytest.approx(0.66, abs=0.01)
    early, late = np.abs(tail[:3000].astype(np.int32)).max(), np.abs(tail[-3000:].astype(np.int32)).max()
    assert early > 10_000 and late < early / 2
