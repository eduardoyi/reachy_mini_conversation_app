"""Speech gestures: a recorded move that matches the sentence Reachy is saying, played as he says it.

Gemini rarely calls ``play_emotion`` (20 times in 338 conversations, 2026-11-18 to 12-02), so Reachy mostly just
talks. A small classifier from Pollen and Hugging Face (``HuggingFaceM4/reachy-gestures``, a multilingual MiniLM
fine-tuned to pick one of the recorded emotions for a sentence) picks the move instead, locally, in a few
milliseconds. Ported from the upstream conversation app (pollen-robotics/reachy_mini_conversation_app#614) and fitted
to Gemini Live, which sends what Reachy says in small pieces ahead of the audio. See docs/features/speech-gestures.md.
"""

import re
import json
import time
import asyncio
import logging
import threading
from typing import Any, Final, Literal
from pathlib import Path
from collections.abc import Callable

import numpy as np
from numpy.typing import NDArray

from reachy_mini_conversation_app.config import config
from reachy_mini_conversation_app.dance_emotion_moves import EmotionQueueMove, emotions_library


logger = logging.getLogger(__name__)

# MiniLM fine-tuned to pick a gesture, with one output layer for what the robot says and one for what it hears.
_MODEL_REPO: Final[str] = "HuggingFaceM4/reachy-gestures"
_MODEL_REVISION: Final[str] = "027bfbeb49656ecb623f89d329c32c190e712c68"
# The fine-tuned model keeps the base model's tokenizer, published there as a SentencePiece file.
_TOKENIZER_REPO: Final[str] = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
_TOKENIZER_REVISION: Final[str] = "e8f8c211226b894fcb81acc59f3b34ba3efd5f42"
_MAX_TOKENS: Final[int] = 64  # the length the model was trained on
_EMBEDDING_SCALE: Final[float] = 10.0  # the output layers read the normalized sentence embedding at this scale
MAX_GESTURE_S: Final[float] = 3.0
_SLOWDOWN_S: Final[float] = 0.5
# How sure the model must be of a gesture at each level (upstream's values, chosen on its test sets). Over 15 days
# of Reachy's own Spanish lines, "when_sure" gestured on 47% of sentences, and its picks read right.
LEVEL_THRESHOLDS: Final[dict[str, float]] = {"when_necessary": 0.8, "when_sure": 0.4, "when_unsure": 0.05}

# Spoken Spanish runs at about this many characters a second; it places a sentence within the audio queued so far.
_CHARS_PER_S: Final[float] = 14.0
# A sentence ends at one of these, followed by a space or the end of the text so far.
_SENTENCE_END = re.compile(r"[.!?…]+[\"'»”)]*(?:\s+|$)")
# After a reply has played, the model loads this much later: loading holds Python's lock for a moment.
_LOAD_MARGIN_S: Final[float] = 0.5
# Tools that move the head themselves: the rest of that turn gets no gestures on top.
MOVING_TOOLS: Final[frozenset[str]] = frozenset(
    {
        "dance",
        "play_emotion",
        "move_head",
        "sweep_look",
        "head_tracking",
        "camera",
        "take_photo",
        "magazine_cover",
        "go_to_sleep",
        "turn_off",
        "play_game",
    }
)

# Reactions to what people say: a negative one needs at least this many words. Over 15 days of records, single
# words Gemini misheard ("emergência", "Bitch") were the reactions most often wrong.
NEGATIVE_GESTURES: Final[frozenset[str]] = frozenset(
    {"downcast1", "fear1", "disgusted1", "irritated1", "rage1", "resigned1"}
)
_NEGATIVE_REACTION_MIN_WORDS: Final[int] = 3
# Korean, Japanese, Chinese, Cyrillic, Arabic: nobody at home speaks them, so such a transcript is a mishearing.
_FOREIGN_SCRIPT = re.compile(r"[\u0400-\u04ff\u0600-\u06ff\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]")

GestureKind = Literal["say", "react"]


class GestureMove(EmotionQueueMove):
    """A recorded emotion cut to gesture length, slowing to a stop instead of freezing mid-motion."""

    probability = 0.0  # how sure the model was of it, for the log

    @property
    def duration(self) -> float:
        """Length of the gesture in seconds."""
        return min(super().duration, MAX_GESTURE_S)

    def evaluate(self, t: float) -> tuple[NDArray[np.float64] | None, NDArray[np.float64] | None, float | None]:
        """Evaluate the gesture at time t."""
        slowdown_starts_at = self.duration - _SLOWDOWN_S
        if self.duration < super().duration and t > slowdown_starts_at:
            progress = min(1.0, (t - slowdown_starts_at) / _SLOWDOWN_S)
            t = slowdown_starts_at + _SLOWDOWN_S * (progress - progress**2 / 2)
        return super().evaluate(t)


class GestureLibrary:
    """Pick the recorded move that fits something Reachy says (or hears), using the small trained classifier."""

    def __init__(self) -> None:
        """Download (once, into the Hugging Face cache) and load the gesture model, its tokenizer and the moves."""
        import onnxruntime as ort
        from sentencepiece import SentencePieceProcessor
        from huggingface_hub import hf_hub_download

        started = time.perf_counter()
        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        self._session = ort.InferenceSession(
            hf_hub_download(_MODEL_REPO, "model_qint8.onnx", revision=_MODEL_REVISION),
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )
        self._tokenizer = SentencePieceProcessor(
            model_file=hf_hub_download(_TOKENIZER_REPO, "sentencepiece.bpe.model", revision=_TOKENIZER_REVISION)
        )
        with np.load(hf_hub_download(_MODEL_REPO, "gesture_heads.npz", revision=_MODEL_REVISION)) as heads:
            self._heads: dict[str, tuple[NDArray[np.float32], NDArray[np.float32]]] = {
                kind: (heads[f"{kind}_weight"], heads[f"{kind}_bias"]) for kind in ("say", "react")
            }
        labels_path = Path(hf_hub_download(_MODEL_REPO, "gesture_labels.json", revision=_MODEL_REVISION))
        labels = json.loads(labels_path.read_text(encoding="utf-8"))
        self._recorded_moves = emotions_library()
        available = set(self._recorded_moves.list_moves())
        # "none" and moves missing from the library map to None: the sentence gets no gesture.
        self._labels: dict[str, list[str | None]] = {}
        self._none_index: dict[str, int] = {}
        for kind in ("say", "react"):
            self._none_index[kind] = labels[kind].index("none")
            for name in labels[kind]:
                if name != "none" and name not in available:
                    logger.warning("Gesture move %s is missing from the emotions library", name)
            self._labels[kind] = [name if name in available else None for name in labels[kind]]
        logger.info("Gesture model loaded in %.1f s", time.perf_counter() - started)

    def _embed(self, text: str) -> NDArray[np.float32]:
        # XLM-R ids are the SentencePiece ids shifted by one, between <s> (0) and </s> (2); 3 is unknown.
        # A long turn keeps its end: how it finished is what to react to.
        pieces = self._tokenizer.encode([text])[0][-(_MAX_TOKENS - 2) :]
        input_ids = np.array([[0, *(piece + 1 if piece else 3 for piece in pieces), 2]], dtype=np.int64)
        token_embeddings = self._session.run(
            None,
            {
                "input_ids": input_ids,
                "attention_mask": np.ones_like(input_ids),
                "token_type_ids": np.zeros_like(input_ids),
            },
        )[0][0]
        embedding = token_embeddings.mean(axis=0)
        normalized: NDArray[np.float32] = embedding / np.linalg.norm(embedding)
        return normalized

    def pick(self, text: str, kind: GestureKind) -> tuple[str | None, float]:
        """Return the likeliest gesture for ``text`` other than "none", with its probability.

        The name is None when that gesture is missing from the emotions library.
        """
        weight, bias = self._heads[kind]
        logits = weight @ (self._embed(text) * _EMBEDDING_SCALE) + bias
        probabilities = np.exp(logits - logits.max())
        probabilities /= probabilities.sum()
        probabilities[self._none_index[kind]] = -1.0
        best = int(probabilities.argmax())
        return self._labels[kind][best], float(probabilities[best])

    def match(self, text: str, kind: GestureKind) -> GestureMove | None:
        """Return the move for something Reachy says or hears, or None when the model is not sure enough.

        The likeliest gesture plays when the model gives it at least the threshold of ``config.GESTURES_LEVEL``,
        even if "no gesture" is likelier: that is how the livelier levels play more gestures.
        """
        if not text.strip():
            return None
        name, probability = self.pick(text, kind)
        threshold = LEVEL_THRESHOLDS.get(config.GESTURES_LEVEL, LEVEL_THRESHOLDS["when_sure"])
        if name is None or probability < threshold:
            return None
        move = GestureMove(name, self._recorded_moves)
        move.probability = probability
        return move


_library: GestureLibrary | None = None
_library_lock = threading.Lock()
_loading = False


def loaded_library() -> GestureLibrary | None:
    """Return the gesture model once it has loaded, else None."""
    return _library


def load_library_in_background() -> None:
    """Load the gesture model once per process, on a worker thread; a failure leaves gestures off."""
    global _loading
    with _library_lock:
        if _library is not None or _loading:
            return
        _loading = True

    def load() -> None:
        global _library, _loading
        try:
            library = GestureLibrary()
        except Exception as error:
            logger.warning("Gestures unavailable: %s", error)
            return  # _loading stays set: no retry in this process
        with _library_lock:
            _library = library
            _loading = False

    threading.Thread(target=load, name="gesture-model", daemon=True).start()


def _speech_seconds(text: str) -> float:
    return len(text) / _CHARS_PER_S


class SpeechGestures:
    """Turn what Reachy says into gestures timed to its audio, for a provider that streams text and audio.

    Call everything from the event loop. ``audio`` for every chunk of Reachy's voice as it arrives, ``said`` for
    every piece of its transcript, ``heard`` for every piece of what the person said, ``reply_finished`` when the reply's audio is all in, ``turn_complete`` at the
    end of the turn, ``tool_call`` for each tool Gemini calls and ``cancel`` when Reachy is interrupted.
    ``paused`` returns True while something else owns Reachy (a game or story).
    """

    def __init__(
        self,
        movement_manager: Any,
        *,
        paused: Callable[[], bool] = lambda: False,
        library: Callable[[], GestureLibrary | None] = loaded_library,
        load: Callable[[], None] = load_library_in_background,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Play gestures through ``movement_manager``; ``library``, ``load`` and ``clock`` are seams for tests."""
        self._movement_manager = movement_manager
        self._paused = paused
        self._library = library
        self._load = load
        self._clock = clock
        self._text = ""
        self._text_starts_at = 0.0  # when the audio for the start of ``_text`` plays
        self._audio_ends_at = 0.0  # when the audio received so far finishes playing
        self._gesture_ends_at = 0.0
        self._moving_tool = False  # a tool moving the head was called this turn
        self._timers: list[asyncio.TimerHandle] = []
        self._heard = ""  # what the person has said this turn, until Reachy reacts to it
        self._reacted = False

    def heard(self, piece: str, *, finished: bool = False) -> None:
        """Take the next piece of what the person says; once their turn is in, Reachy may react to it."""
        if self._reacted:
            return
        self._heard += piece
        if finished:
            self._react()

    def audio(self, samples: int, sample_rate: int) -> None:
        """Count a chunk of Reachy's voice: it plays after the audio already queued."""
        if self._heard.strip() and not self._reacted:
            self._react()  # the answer starts before the person's transcript said it was finished
        if sample_rate > 0:
            self._audio_ends_at = max(self._clock(), self._audio_ends_at) + samples / sample_rate

    def said(self, piece: str) -> None:
        """Take the next piece of what Reachy says; each finished sentence may get a gesture."""
        if not piece:
            return
        if not self._text.strip():
            # A piece arrives with (or just after) its audio: it started playing about its length before the end.
            self._text = ""
            self._text_starts_at = self._placed(piece)
        self._text += piece
        while True:
            end = _SENTENCE_END.search(self._text)
            if end is None:
                return
            sentence, self._text = self._text[: end.end()], self._text[end.end() :]
            starts_at = self._text_starts_at
            if self._text.strip():
                # The next sentence began in this piece, at the end of the audio received with it.
                self._text_starts_at = self._placed(self._text)
            self._gesture(sentence.strip(), starts_at)

    def _placed(self, text: str) -> float:
        """When ``text``, the end of what has arrived, starts playing: its length before the audio queued ends."""
        return max(self._clock(), self._audio_ends_at - _speech_seconds(text))

    def reply_finished(self) -> None:
        """End the reply's last sentence, even without a full stop: its audio is all in."""
        if self._text.strip():
            self._gesture(self._text.strip(), self._text_starts_at)
        self._text = ""

    def turn_complete(self) -> None:
        """End the turn; the next may gesture again. Loads the model once this reply has played, the first time."""
        self.reply_finished()
        self._moving_tool = False
        self._heard = ""
        self._reacted = False
        if config.GESTURES_ENABLED and self._library() is None:
            delay = max(0.0, self._audio_ends_at - self._clock()) + _LOAD_MARGIN_S
            asyncio.get_running_loop().call_later(delay, self._load)

    def tool_call(self, name: str) -> None:
        """Let a tool that moves the head take over: drop gestures waiting to play and add none this turn."""
        if name in MOVING_TOOLS:
            self._moving_tool = True
            self._drop_pending()

    def cancel(self) -> None:
        """Reachy was interrupted: forget the reply and drop gestures waiting to play.

        A gesture already playing finishes (at most 3 s, slowing to a stop) rather than freezing mid-motion.
        """
        self._text = ""
        self._audio_ends_at = 0.0
        self._heard = ""
        self._reacted = False
        self._drop_pending()

    def _drop_pending(self) -> None:
        for timer in self._timers:
            timer.cancel()
        self._timers.clear()
        self._gesture_ends_at = min(self._gesture_ends_at, self._clock())
        self._movement_manager.cancel_gesture()

    def _gesture(self, sentence: str, starts_at: float) -> None:
        if not sentence or not config.GESTURES_ENABLED or self._moving_tool or self._paused():
            return
        library = self._library()
        if library is None:
            return
        now = self._clock()
        if starts_at < self._gesture_ends_at:
            return  # the previous sentence's gesture is still playing
        if starts_at + _speech_seconds(sentence) < now:
            return  # its text came after its audio had played
        try:
            move = library.match(sentence, "say")
        except Exception as error:
            logger.warning("Gesture matching failed: %s", type(error).__name__)
            return
        if move is None:
            return
        lead = starts_at - now
        delay = max(0.0, lead)
        self._gesture_ends_at = now + delay + move.duration
        # The sentence stays out of the log (transcripts are private); the move and its timing are enough.
        logger.info(
            "Gesture %s (p=%.2f) for a %d-character sentence starts in %+.2f s",
            move.emotion_name,
            move.probability,
            len(sentence),
            lead,
        )
        loop = asyncio.get_running_loop()
        self._timers = [timer for timer in self._timers if not timer.cancelled() and timer.when() > loop.time()]
        self._timers.append(loop.call_later(delay, self._play, move))

    def _react(self) -> None:
        """React to what the person said, before Reachy answers; never on top of his answer."""
        text, self._heard, self._reacted = self._heard.strip(), "", True
        if not text or not config.GESTURES_ENABLED or not config.GESTURES_REACT_ENABLED or self._paused():
            return
        library = self._library()
        if library is None or _FOREIGN_SCRIPT.search(text):
            return
        now = self._clock()
        if now < self._audio_ends_at or now < self._gesture_ends_at:
            return  # he is already answering, or still moving
        try:
            move = library.match(text, "react")
        except Exception as error:
            logger.warning("Gesture matching failed: %s", type(error).__name__)
            return
        if move is None:
            return
        words = len(text.split())
        if move.emotion_name in NEGATIVE_GESTURES and words < _NEGATIVE_REACTION_MIN_WORDS:
            logger.info("Reaction %s (p=%.2f) skipped: %d words", move.emotion_name, move.probability, words)
            return
        self._gesture_ends_at = now + move.duration
        logger.info("Reaction %s (p=%.2f) to a %d-word turn", move.emotion_name, move.probability, words)
        self._timers.append(asyncio.get_running_loop().call_later(0.0, self._play, move))

    def _play(self, move: GestureMove) -> None:
        if self._paused() or self._moving_tool:
            return
        self._movement_manager.play_gesture(move)
