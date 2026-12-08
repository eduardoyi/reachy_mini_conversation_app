"""Fun voices for the intercom: what someone says on the phone comes out of Reachy as a robot, a mouse, a giant...

Each voice is a short chain of streaming effects. The phone's voice arrives in ~100 ms pieces, so every effect
keeps the little history it needs to join one piece smoothly onto the next. A voice also has a tail (an echo's
last repeats), played after the person lets go.
"""

from __future__ import annotations
from typing import Final
from collections.abc import Callable

import numpy as np
from numpy.typing import NDArray


SAMPLE_RATE: Final[int] = 16_000
NORMAL: Final[str] = "normal"


class _History:
    """The last ``keep`` samples seen, so an effect can look back across piece boundaries."""

    def __init__(self, keep: int) -> None:
        self.keep = keep
        self._samples = np.zeros(keep, dtype=np.float32)

    def extend(self, piece: NDArray[np.float32]) -> NDArray[np.float32]:
        """Return the history followed by ``piece`` (piece sample ``k`` is at ``keep + k``), and remember it."""
        joined = np.concatenate((self._samples, piece))
        self._samples = joined[len(joined) - self.keep :]
        return joined


def _read(samples: NDArray[np.float32], at: NDArray[np.float64]) -> NDArray[np.float32]:
    """Return ``samples`` read at fractional positions ``at`` (linear interpolation)."""
    whole = np.floor(at).astype(np.int64)
    part = (at - whole).astype(np.float32)
    return samples[whole] * (1 - part) + samples[whole + 1] * part


class _Effect:
    tail = 0  # samples it keeps sounding after the voice ends

    def process(self, piece: NDArray[np.float32]) -> NDArray[np.float32]:
        """Return the next ``piece`` of the voice with the effect (as many samples as came in)."""
        raise NotImplementedError


class PitchShift(_Effect):
    """Raise or lower the pitch by ``ratio`` (1.5 is a fifth up), keeping the timing.

    Two read heads sweep through a short delay line at ``ratio`` times the normal speed, each faded out as it
    jumps back, the other faded in (the classic tape-head shifter). It moves the voice's whole character with
    the pitch, which is what makes a mouse squeaky and a giant boom.
    """

    def __init__(self, ratio: float, window_s: float = 0.05) -> None:
        """Shift by ``ratio`` through a ``window_s`` delay line (longer is smoother for deep voices, but lags)."""
        self._window = int(SAMPLE_RATE * window_s)
        self._step = (1.0 - ratio) / self._window  # how the heads' delay changes per sample, as a share of it
        self._phase = 0.0
        self._history = _History(self._window + 2)
        self.tail = self._window

    def process(self, piece: NDArray[np.float32]) -> NDArray[np.float32]:
        """Return the next ``piece`` with the effect."""
        joined = self._history.extend(piece)
        index = np.arange(len(piece))
        phase = (self._phase + self._step * index) % 1.0
        self._phase = (self._phase + self._step * len(piece)) % 1.0
        out = np.zeros(len(piece), dtype=np.float32)
        for offset in (0.0, 0.5):
            head = (phase + offset) % 1.0
            delay = head * self._window + 1
            out += _read(joined, self._history.keep + index - delay) * np.sin(np.pi * head).astype(np.float32) ** 2
        return out


class RingMod(_Effect):
    """Multiply the voice by a tone of ``hertz``: a low one gives a robot's buzz, a higher one a metallic clang."""

    def __init__(self, hertz: float, wet: float = 1.0) -> None:
        """Ring the voice at ``hertz``; ``wet`` is how much of it is ringed (1 all, 0 none)."""
        self._step = 2 * np.pi * hertz / SAMPLE_RATE
        self._phase = 0.0
        self._wet = wet

    def process(self, piece: NDArray[np.float32]) -> NDArray[np.float32]:
        """Return the next ``piece`` with the effect."""
        carrier = np.sin(self._phase + self._step * np.arange(len(piece))).astype(np.float32)
        self._phase = (self._phase + self._step * len(piece)) % (2 * np.pi)
        return piece * (1 - self._wet + self._wet * carrier)


class Echo(_Effect):
    """Add delayed copies of the voice: ``taps`` are (seconds later, how loud)."""

    def __init__(self, taps: list[tuple[float, float]]) -> None:
        """Repeat the voice at each of ``taps``."""
        self._taps = [(int(SAMPLE_RATE * seconds), gain) for seconds, gain in taps]
        self._history = _History(max(delay for delay, _ in self._taps))
        self.tail = self._history.keep

    def process(self, piece: NDArray[np.float32]) -> NDArray[np.float32]:
        """Return the next ``piece`` with the effect."""
        joined = self._history.extend(piece)
        out = piece.copy()
        start = self._history.keep
        for delay, gain in self._taps:
            out += gain * joined[start - delay : start - delay + len(piece)]
        return out


class Wobble(_Effect):
    """Vibrato: the pitch wavers ``hertz`` times a second, by up to ``depth_s`` of delay."""

    def __init__(self, hertz: float, depth_s: float) -> None:
        """Waver ``hertz`` times a second by up to ``depth_s``."""
        self._step = 2 * np.pi * hertz / SAMPLE_RATE
        self._phase = 0.0
        self._depth = SAMPLE_RATE * depth_s
        self._history = _History(int(2 * self._depth) + 3)
        self.tail = self._history.keep

    def process(self, piece: NDArray[np.float32]) -> NDArray[np.float32]:
        """Return the next ``piece`` with the effect."""
        joined = self._history.extend(piece)
        index = np.arange(len(piece))
        delay = self._depth * (1 + np.sin(self._phase + self._step * index)) + 1
        self._phase = (self._phase + self._step * len(piece)) % (2 * np.pi)
        return _read(joined, self._history.keep + index - delay)


# name -> (shown on the phone, how to make its effects). The chain is made fresh for each hold of the button.
VOICES: Final[dict[str, tuple[str, Callable[[], list[_Effect]]]]] = {
    "robot": ("Robot", lambda: [Echo([(0.006, 0.6)]), RingMod(32)]),
    "mouse": ("Mouse", lambda: [PitchShift(1.6)]),
    "giant": ("Giant", lambda: [PitchShift(0.62, window_s=0.07)]),
    "alien": ("Alien", lambda: [PitchShift(1.25), Wobble(7, 0.003), RingMod(180, wet=0.35)]),
    "echo": ("Echo", lambda: [Echo([(0.22, 0.5), (0.44, 0.28), (0.66, 0.14)])]),
}


class Voice:
    """One talk's voice effect, streaming 16 kHz 16-bit pieces in and out."""

    def __init__(self, name: str) -> None:
        """Make the voice called ``name``; an unknown name (or ``NORMAL``) leaves the voice as it is."""
        known = VOICES.get(name)
        self.name = name if known else NORMAL
        self._effects = known[1]() if known else []

    def process(self, piece: NDArray[np.int16]) -> NDArray[np.int16]:
        """Return ``piece`` in this voice (the same array when the voice is normal)."""
        if not self._effects or not piece.size:
            return piece
        sound = piece.astype(np.float32)
        for effect in self._effects:
            sound = effect.process(sound)
        return np.clip(np.round(sound), -32768, 32767).astype(np.int16)

    def tail(self) -> NDArray[np.int16]:
        """Return what still sounds once the voice has ended (an echo's last repeats); empty if nothing."""
        length = sum(effect.tail for effect in self._effects)
        return self.process(np.zeros(length, dtype=np.int16)) if length else np.zeros(0, dtype=np.int16)
