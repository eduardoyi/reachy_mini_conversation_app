"""Recognize enrolled adults by voice from what was just said, so they can pass the adults-only gate."""

from __future__ import annotations
import io
import sys
import json
import time
import wave
import logging
import argparse
import tempfile
import threading
from typing import Any, Final, Callable
from pathlib import Path
from collections import deque
from dataclasses import dataclass

import numpy as np
import onnxruntime as ort
from numpy.typing import NDArray
from huggingface_hub import hf_hub_download

from reachy_mini_conversation_app.streaming import audio_to_mono_int16
from reachy_mini_conversation_app.face_identity import person_id_for
from reachy_mini_conversation_app.conversation_handler import AudioFrame


logger = logging.getLogger(__name__)

MODEL_REPO: Final[str] = "Wespeaker/wespeaker-voxceleb-resnet34-LM"  # CC-BY-4.0
MODEL_FILE: Final[str] = "voxceleb_resnet34_LM.onnx"
MODEL_REVISION: Final[str] = "f0c48c298fd835726c27956a5d617bad7115627e"
MODEL_ID: Final[str] = "wespeaker-voxceleb-resnet34-LM"
VOICES_FILE: Final[str] = "voices.json"

SAMPLE_RATE: Final[int] = 16000
# Measured on 220 hand-labelled clips from Reachy's mic (2026-12-02): at 0.40 Eduardo and Adriana passed 88% and
# no clip of only kids or other adults did (the highest scored 0.35). A clip of Adriana with the kids audible
# scored 0.59: a parent talking counts even when the kids are too.
MATCH_THRESHOLD: Final[float] = 0.40
KEEP_S: Final[float] = 15.0
LOOK_BACK_S: Final[float] = 10.0
MIN_SPEECH_S: Final[float] = 1.0
MAX_SPEECH_S: Final[float] = 6.0
# The end of what was said must match too: a kid talking straight after a parent's request ran into it as one
# utterance and passed as Eduardo (2026-11-26 replay). Checking the last 2 s too blocked every kid clip and kept
# 81% of the parents' requests.
TAIL_S: Final[float] = 2.0
# Echo of his own voice lingers in the room for a moment after his speaker stops.
OWN_VOICE_TAIL_S: Final[float] = 0.3
_FRAME_S: Final[float] = 0.03
_PAUSE_S: Final[float] = 0.6
_BLIP_S: Final[float] = 0.25  # louder stretches shorter than this are clicks and knocks, not speech


@dataclass(frozen=True)
class VoiceMatch:
    """The enrolled person whose voice best matches, and how well (cosine similarity)."""

    person_id: str
    name: str
    score: float


def fbank(pcm: NDArray[np.int16]) -> NDArray[np.float32]:
    """Return Kaldi-compatible 80-bin log-mel filterbank features (25 ms frames every 10 ms, no dither)."""
    x = np.asarray(pcm, dtype=np.float64)
    frame_len, shift, nfft, bins = 400, 160, 512, 80
    if len(x) < frame_len:
        return np.zeros((0, bins), np.float32)
    count = 1 + (len(x) - frame_len) // shift
    frames = x[np.arange(frame_len)[None, :] + shift * np.arange(count)[:, None]]
    frames = frames - frames.mean(1, keepdims=True)
    frames = np.concatenate([frames[:, :1] * 0.03, frames[:, 1:] - 0.97 * frames[:, :-1]], 1)
    frames = frames * (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(frame_len) / (frame_len - 1))) ** 0.85
    power = np.abs(np.fft.rfft(frames, nfft)) ** 2

    def mel(hz: Any) -> Any:
        return 1127.0 * np.log(1 + np.asarray(hz) / 700.0)

    low, high = mel(20.0), mel(SAMPLE_RATE / 2)
    edges = low + np.arange(bins + 2) * (high - low) / (bins + 1)
    bin_mels = mel(np.arange(nfft // 2) * SAMPLE_RATE / nfft)
    left, centre, right = edges[:-2, None], edges[1:-1, None], edges[2:, None]
    weights = np.maximum(0, np.minimum((bin_mels - left) / (centre - left), (right - bin_mels) / (right - centre)))
    energies = power[:, : nfft // 2] @ weights.T
    result: NDArray[np.float32] = np.log(np.maximum(energies, np.finfo(np.float32).eps)).astype(np.float32)
    return result


def load_embedder() -> Callable[[NDArray[np.int16]], NDArray[np.float32]]:
    """Load the speaker model (downloaded once, ~26 MB) and return pcm -> unit-length 256-d voiceprint."""
    model_path = hf_hub_download(MODEL_REPO, MODEL_FILE, revision=MODEL_REVISION)
    options = ort.SessionOptions()
    # One thread, like face recognition, so a check never starves audio or motion.
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    options.log_severity_level = 3
    session = ort.InferenceSession(model_path, options, providers=["CPUExecutionProvider"])
    input_name = session.get_inputs()[0].name

    def embed(pcm: NDArray[np.int16]) -> NDArray[np.float32]:
        features = fbank(pcm)
        features = features - features.mean(0, keepdims=True)
        vector = np.asarray(session.run(None, {input_name: features[None]})[-1][0], dtype=np.float32)
        return (vector / max(float(np.linalg.norm(vector)), 1e-9)).astype(np.float32)

    return embed


def speech_spans(pcm: NDArray[np.int16], usable: NDArray[np.bool_]) -> list[tuple[int, int]]:
    """Return (start, end) sample spans of speech, pauses under ``_PAUSE_S`` joined, skipping unusable samples."""
    size = int(SAMPLE_RATE * _FRAME_S)
    count = len(pcm) // size
    if count == 0:
        return []
    frames = pcm[: count * size].astype(np.float32).reshape(count, size)
    level = 10 * np.log10((frames**2).mean(1) + 1e-6)
    loud = (level > max(float(np.percentile(level, 20)) + 10, 40)) & usable[: count * size].reshape(count, size).all(1)
    spans: list[list[int]] = []
    for index, on in enumerate(loud):
        if not on:
            continue
        if spans and (index - spans[-1][1]) * _FRAME_S < _PAUSE_S:
            spans[-1][1] = index + 1
        else:
            spans.append([index, index + 1])
    return [(start * size, end * size) for start, end in spans]


def load_voices(path: Path) -> dict[str, tuple[str, NDArray[np.float32]]]:
    """Return person_id -> (name, voiceprint) from ``path``; empty when missing, unreadable or another model's."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        logger.warning("Voiceprints unreadable at %s: %s", path, type(error).__name__)
        return {}
    if not isinstance(data, dict) or data.get("model") != MODEL_ID:
        logger.warning("Voiceprints at %s are for another model; ignoring them", path)
        return {}
    voices: dict[str, tuple[str, NDArray[np.float32]]] = {}
    for person in data.get("people") or []:
        vector = np.asarray(person.get("embedding") or [], dtype=np.float32)
        norm = float(np.linalg.norm(vector)) if vector.size else 0.0
        if norm > 0 and isinstance(person.get("person_id"), str):
            voices[person["person_id"]] = (
                str(person.get("name") or person["person_id"]),
                (vector / norm).astype(np.float32),
            )
    return voices


def save_voices(path: Path, voices: dict[str, tuple[str, NDArray[np.float32], int]]) -> None:
    """Write person_id -> (name, voiceprint, clips) to ``path`` atomically, readable only by this user."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    people = [
        {"person_id": pid, "name": name, "clips": clips, "embedding": [round(float(v), 6) for v in vector]}
        for pid, (name, vector, clips) in sorted(voices.items())
    ]
    payload = json.dumps({"version": 1, "model": MODEL_ID, "people": people})
    with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=f".{path.name}.", delete=False) as handle:
        handle.write(payload)
    Path(handle.name).chmod(0o600)
    Path(handle.name).replace(path)


class VoiceIdentity:
    """Keeps the last few seconds of the room in memory and says whether an allowed adult just spoke."""

    def __init__(
        self,
        voices_path: Path,
        *,
        embedder: Callable[[NDArray[np.int16]], NDArray[np.float32]] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Read the voiceprints at ``voices_path``; the model loads on ``start`` (or first use)."""
        self._voices = load_voices(voices_path)
        self._embedder = embedder
        self._clock = clock
        self._lock = threading.Lock()
        self._model_lock = threading.Lock()
        self._chunks: deque[tuple[float, NDArray[np.int16], bool]] = deque()
        self.own_voice_until: Callable[[], float] | None = None

    @property
    def enrolled(self) -> bool:
        """Whether anyone's voiceprint is known."""
        return bool(self._voices)

    def start(self) -> None:
        """Load the model in the background so the first check is quick."""
        threading.Thread(target=self._model, name="voice-identity-load", daemon=True).start()

    def _model(self) -> Callable[[NDArray[np.int16]], NDArray[np.float32]]:
        with self._model_lock:
            if self._embedder is None:
                self._embedder = load_embedder()
                logger.info("Voice recognition ready (%d voiceprints)", len(self._voices))
            return self._embedder

    def feed(self, frame: AudioFrame) -> None:
        """Keep one microphone frame (memory only, the last ``KEEP_S`` seconds); marks Reachy's own speech."""
        rate, audio = frame
        pcm = audio_to_mono_int16(audio)
        if rate != SAMPLE_RATE:
            if rate <= 0 or len(pcm) == 0:
                return
            positions = np.arange(0, len(pcm), rate / SAMPLE_RATE)
            pcm = np.interp(positions, np.arange(len(pcm)), pcm).astype(np.int16)
        now = self._clock()
        own_until = self.own_voice_until() if self.own_voice_until is not None else 0.0
        own = now < own_until + OWN_VOICE_TAIL_S
        with self._lock:
            self._chunks.append((now, pcm, own))
            while self._chunks and now - self._chunks[0][0] > KEEP_S:
                self._chunks.popleft()

    def _last_utterance(self) -> NDArray[np.int16] | None:
        """Return the last thing said (up to ``MAX_SPEECH_S``), or None when under ``MIN_SPEECH_S``."""
        now = self._clock()
        with self._lock:
            recent = [(pcm, own) for at, pcm, own in self._chunks if now - at <= LOOK_BACK_S]
        if not recent:
            return None
        pcm = np.concatenate([chunk for chunk, _ in recent])
        usable = np.concatenate([np.full(len(chunk), not own) for chunk, own in recent])
        # A click after the sentence must not hide it; a short word ("¡sí!") still counts as the last thing said.
        blip = _BLIP_S * SAMPLE_RATE
        spans = [(start, end) for start, end in speech_spans(pcm, usable) if end - start >= blip]
        if not spans:
            return None
        start, end = spans[-1]
        start = max(start, end - int(MAX_SPEECH_S * SAMPLE_RATE))
        if end - start < MIN_SPEECH_S * SAMPLE_RATE:
            return None
        return pcm[start:end]

    def recent_audio_wav(self, seconds: float, *, exclude_own: bool = True) -> bytes | None:
        """Return up to the last ``seconds`` of room audio as 16 kHz mono WAV, or None when empty."""
        if seconds <= 0:
            return None
        now = self._clock()
        with self._lock:
            chunks = [pcm for at, pcm, own in self._chunks if now - at <= seconds and (not exclude_own or not own)]
        if not chunks:
            return None
        pcm = np.concatenate(chunks)
        max_samples = int(seconds * SAMPLE_RATE)
        if len(pcm) > max_samples:
            pcm = pcm[-max_samples:]
        if len(pcm) == 0:
            return None
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(SAMPLE_RATE)
            handle.writeframes(pcm.tobytes())
        return buffer.getvalue()

    def who_spoke(self, allowed: frozenset[str]) -> VoiceMatch | None:
        """Return the allowed person whose voice matches the last thing said and its end, else None; blocking."""
        if not self._voices or not allowed:
            return None
        speech = self._last_utterance()
        if speech is None:
            logger.info("Voice check: no clear speech in the last %.0f s", LOOK_BACK_S)
            return None
        tail = speech[-int(TAIL_S * SAMPLE_RATE) :]
        try:
            embed = self._model()
            vectors = (
                [embed(speech)]
                if len(speech) - len(tail) < MIN_SPEECH_S * SAMPLE_RATE
                else [embed(speech), embed(tail)]
            )
        except Exception as error:
            logger.warning("Voice check failed: %s", type(error).__name__)
            return None
        scored = sorted(
            ((min(float(vector @ v) for vector in vectors), pid, name) for pid, (name, v) in self._voices.items()),
            reverse=True,
        )
        score, person_id, name = scored[0]
        passed = score >= MATCH_THRESHOLD and person_id in allowed
        logger.info(
            "Voice check: %s (%s; %.1f s of speech)",
            "recognized " + name if passed else "no allowed voice",
            ", ".join(f"{n} {s:.2f}" for s, _, n in scored),
            len(speech) / SAMPLE_RATE,
        )
        return VoiceMatch(person_id, name, score) if passed else None


def voices_path_for(memory_dir: Path) -> Path:
    """Return the voiceprint file next to the household memory and faces."""
    return memory_dir / "voices" / VOICES_FILE


def _enroll(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Set someone's voiceprint from 16 kHz mono WAV clips of them alone.")
    parser.add_argument("voices", type=Path, help="voiceprint file, e.g. <memory dir>/voices/voices.json")
    parser.add_argument("name")
    parser.add_argument("clips", type=Path, nargs="+")
    args = parser.parse_args(argv)
    embed = load_embedder()
    vectors = []
    for clip in args.clips:
        with wave.open(str(clip)) as reader:
            if reader.getframerate() != SAMPLE_RATE or reader.getnchannels() != 1 or reader.getsampwidth() != 2:
                parser.error(f"{clip} is not 16 kHz mono 16-bit")
            vectors.append(embed(np.frombuffer(reader.readframes(reader.getnframes()), dtype="<i2")))
    centre = np.mean(vectors, 0)
    existing = {pid: (name, vector, 0) for pid, (name, vector) in load_voices(args.voices).items()}
    existing[person_id_for(args.name)] = (args.name, centre / np.linalg.norm(centre), len(vectors))
    save_voices(args.voices, existing)
    logger.info("Saved %s's voiceprint from %d clips to %s", args.name, len(vectors), args.voices)
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    sys.exit(_enroll(sys.argv[1:]))
