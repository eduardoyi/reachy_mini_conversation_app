"""Tests for the name ear: a score of the wake audio in place of reading its transcript."""

import json
import asyncio
import importlib.util
from typing import Any
from pathlib import Path

import httpx
import numpy as np
import pytest

from reachy_mini_conversation_app import config
from reachy_mini_conversation_app.wake_word import WakeWordDetection
from reachy_mini_conversation_app.wake_clips import WakeClipRecorder
from reachy_mini_conversation_app.hybrid_runtime import NameEar, RuntimeMode, HybridRuntime
from reachy_mini_conversation_app.conversation_handler import AudioFrame
from reachy_mini_conversation_app.local_audio_backends import LocalSTTError, OpenAICompatibleLocalSTT


_SPEC = importlib.util.spec_from_file_location(
    "whisper_server", Path(__file__).resolve().parents[1] / "scripts" / "whisper_server.py"
)
assert _SPEC is not None and _SPEC.loader is not None
whisper_server = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(whisper_server)

RATE = 16_000


def _ear(margins: list[float], heard: list[int]) -> NameEar:
    async def ear(audio: AudioFrame) -> float:
        heard.append(audio[1].size)
        return margins[min(len(heard), len(margins)) - 1]

    return ear


def _runtime(tmp_path: Path, ear: NameEar, *, transcript: str, decides: bool = True, asleep: bool = False) -> Any:
    """Return a runtime holding a fire's audio, the texts asked for, and the cues given."""
    asked: list[str] = []
    cues: list[str] = []

    async def read(audio: AudioFrame, *, language: str = "") -> str:
        asked.append(language)
        return transcript

    runtime = HybridRuntime(
        lambda: pytest.fail("no conversation opens in these tests"),
        request_transcriber=read,
        name_check_transcriber=read,
        name_ear=ear,
        name_ear_decides=decides,
        acknowledgement_callback=cues.append,
        start_asleep=asleep,
        wake_clips=WakeClipRecorder(tmp_path, keep_days=14),
    )
    fired_on = (RATE, np.full(RATE, 20, dtype=np.int16))
    runtime._wake_name_audio = runtime._wake_lead_audio = runtime._name_ear_audio = fired_on
    runtime._wake_event = "2027-01-01/120000000-wake"
    runtime._request_clip_queued = [(RATE, np.full(RATE, 20, dtype=np.int16))]
    return runtime, asked, cues


async def _wake(runtime: HybridRuntime, cues: list[str]) -> None:
    """Run an acoustic wake until he reacts, or goes back to listening."""
    activation = asyncio.create_task(runtime.activate("acoustic_wake"))
    for _ in range(400):
        if cues or activation.done():
            break
        await asyncio.sleep(0.01)
    activation.cancel()
    await asyncio.gather(activation, return_exceptions=True)


def _record(tmp_path: Path) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for line in (tmp_path / "2027-01-01" / "events.jsonl").read_text().splitlines():
        merged.update(json.loads(line))
    return merged


@pytest.mark.asyncio
async def test_a_heard_name_wakes_him_without_a_transcript(tmp_path: Path) -> None:
    """One look at the fire is enough, though no speech model would have read the name."""
    heard: list[int] = []
    runtime, asked, cues = _runtime(tmp_path, _ear([1.5], heard), transcript="安静")
    try:
        await _wake(runtime, cues)
        assert cues == ["acoustic_wake"] and heard == [RATE]
        record = _record(tmp_path)
        assert (record["heard"], record["heard_by"], record["ear"], record["ear_margins"]) == (
            True,
            "ear",
            True,
            [1.5],
        )
    finally:
        await runtime.close()


@pytest.mark.parametrize(("second", "wakes"), [(0.2, True), (-3.0, False)])
@pytest.mark.asyncio
async def test_a_miss_is_scored_again_with_what_followed_the_fire(tmp_path: Path, second: float, wakes: bool) -> None:
    """The wake model can fire mid-name; a second miss drops the wake whatever a transcript would say."""
    heard: list[int] = []
    runtime, _asked, cues = _runtime(tmp_path, _ear([-2.0, second], heard), transcript="Richie.")
    try:
        await _wake(runtime, cues)
        assert heard == [RATE, RATE + int(0.4 * RATE)]
        assert bool(cues) is wakes
        if not wakes:
            assert runtime.mode is RuntimeMode.LOCAL_AMBIENT
            assert _record(tmp_path)["outcome"] == "rejected"
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_a_failing_ear_leaves_the_name_to_the_transcript(tmp_path: Path) -> None:
    """With the server's ear gone, he wakes as he did before."""

    async def broken(_audio: AudioFrame) -> float:
        raise LocalSTTError("HTTP 404")

    runtime, asked, cues = _runtime(tmp_path, broken, transcript="Richie.")
    try:
        await _wake(runtime, cues)
        assert cues == ["acoustic_wake"] and asked
    finally:
        await runtime.close()


@pytest.mark.parametrize(("decides", "asleep"), [(False, False), (True, True)])
@pytest.mark.asyncio
async def test_only_noting_or_asleep_the_transcript_decides(tmp_path: Path, decides: bool, asleep: bool) -> None:
    """The score is recorded, but in log mode, and asleep (where the name must come first), it wakes nobody."""
    heard: list[int] = []
    runtime, asked, cues = _runtime(tmp_path, _ear([2.0], heard), transcript="so", decides=decides, asleep=asleep)
    try:
        await _wake(runtime, cues)
        assert cues == [] and asked and heard
        record = _record(tmp_path)
        assert record["ear"] is True and record["heard"] is False
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_every_check_gets_what_was_said_while_an_earlier_fire_was_checked(tmp_path: Path) -> None:
    """A name repeated at once used to reach the next check with a second of it missing."""
    runtime, _, _ = _runtime(tmp_path, _ear([1.0], []), transcript="")
    runtime._name_ear_audio = None
    activations: list[str] = []

    async def activate(reason: str) -> bool:
        activations.append(reason)
        return True

    class Detector:
        fires = False

        def reset(self) -> None: ...

        def rearm(self) -> None: ...

        def process_audio(self, _pcm: bytes, _rate: int) -> WakeWordDetection | None:
            return WakeWordDetection("richie", "", True, True, "acoustic", 0.0, None, 0.9) if self.fires else None

    detector = Detector()
    runtime._acoustic_wake_detector = detector
    runtime.activate = activate

    async def hear(level: int) -> None:
        await runtime._observe_acoustic_frame((RATE, np.full(RATE, level, dtype=np.int16)), runtime._acoustic_epoch)

    await hear(1)
    await hear(2)
    runtime._mode = RuntimeMode.LOCAL_COMMAND  # an earlier fire is being checked
    await hear(3)
    runtime._mode = RuntimeMode.LOCAL_AMBIENT
    detector.fires = True
    await hear(4)
    await asyncio.sleep(0)

    assert activations == ["acoustic_wake"]
    assert runtime._name_ear_audio is not None
    assert [int(level) for level in np.unique(runtime._name_ear_audio[1])] == [2, 3, 4]
    assert 3 in runtime._wake_name_audio[1]


@pytest.mark.asyncio
async def test_the_client_returns_the_score_over_the_threshold() -> None:
    """It asks the loopback server beside the transcription endpoint and refuses a malformed answer."""
    urls: list[str] = []
    answers = [{"score": 3.0, "threshold": 2.0}, {"score": 3.0}]

    def handle(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        return httpx.Response(200, json=answers[len(urls) - 1])

    stt = OpenAICompatibleLocalSTT("http://127.0.0.1:8766/v1", transport=httpx.MockTransport(handle))
    audio = (RATE, np.zeros(RATE, dtype=np.int16))
    assert await stt.name_margin(audio) == 1.0
    with pytest.raises(LocalSTTError):
        await stt.name_margin(audio)
    assert urls[0] == "http://127.0.0.1:8766/v1/audio/name"


def test_the_server_scores_a_clip_only_with_an_ear_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without one it answers 404, which the app takes as no ear."""
    from fastapi.testclient import TestClient

    class _Ear:
        threshold = 1.25

        def score(self, audio: Any) -> float:
            return float(audio.size)

    monkeypatch.setattr(whisper_server, "load_audio", lambda _clip: (np.zeros(3), 0.0))
    clip = {"file": ("a.wav", b"x")}
    with_ear = TestClient(whisper_server.build_app(object(), None, _Ear()))
    assert with_ear.post("/v1/audio/name", files=clip).json() == {"score": 3.0, "threshold": 1.25}
    assert with_ear.post("/v1/audio/name").status_code == 422
    assert TestClient(whisper_server.build_app(object())).post("/v1/audio/name", files=clip).status_code == 404


def test_the_ear_needs_qwen_and_a_readable_file(tmp_path: Path) -> None:
    """Anything else leaves the server running without it."""
    assert whisper_server.load_name_ear(None, object()) is None
    assert whisper_server.load_name_ear(str(tmp_path / "ear.npz"), object()) is None
    qwen = object.__new__(whisper_server.QwenTranscriber)
    qwen.session = None
    assert whisper_server.load_name_ear(str(tmp_path / "missing.npz"), qwen) is None


def test_head_scores_attends_to_the_loudest_evidence() -> None:
    """One trained copy, by hand: a token carrying the learned direction raises the score wherever it is."""
    head = {
        "in_w": np.array([[[1.0, 0.0, 0.0]]]),
        "in_b": np.zeros((1, 1)),
        "pos": np.zeros((1, 4, 1)),
        "conv_w": np.zeros((1, 1, 1, 3)),
        "conv_b": np.zeros((1, 1)),
        "att_w": np.array([[5.0]]),
        "out_w": np.array([[1.0]]),
        "out_b": np.array([-1.0]),
    }
    quiet = np.tile([0.0, 1.0, -1.0], (4, 1))
    named = quiet.copy()
    named[2] = [2.0, -1.0, -1.0]
    assert whisper_server.head_scores(head, quiet) == pytest.approx([-1.0])
    assert whisper_server.head_scores(head, named)[0] > 0.3


@pytest.mark.parametrize(("raw", "mode"), [("", "off"), ("LOG", "log"), ("on", "on"), ("maybe", "off")])
def test_the_setting_is_off_unless_it_says_otherwise(monkeypatch: pytest.MonkeyPatch, raw: str, mode: str) -> None:
    """A typo must not put an untested check in charge."""
    monkeypatch.setenv(config.WAKE_NAME_EAR_ENV, raw)
    assert config.resolve_wake_name_ear() == mode


@pytest.mark.parametrize(
    ("margins", "asleep", "fires_meanwhile", "looks", "wakes"),
    [
        ([1.9], False, False, 1, True),  # the call ignored on 2027-01-02
        ([0.5, 2.0], False, False, 2, True),  # the name was still being said
        ([1.4, 1.4, 1.4], False, False, 3, False),  # enough for a real fire, not for a near one
        ([1.9], True, False, 0, False),
        ([1.9], False, True, 1, False),  # the real fire that came in between has it
    ],
)
@pytest.mark.asyncio
async def test_a_near_fire_wakes_him_only_when_the_ear_is_sure(
    tmp_path: Path, margins: list[float], asleep: bool, fires_meanwhile: bool, looks: int, wakes: bool
) -> None:
    """A score just under the threshold reaches the ear, which must be surer than after a real fire."""
    heard: list[int] = []
    ear = _ear(margins, heard)

    async def listen(audio: AudioFrame) -> float:
        if fires_meanwhile:
            runtime._mode = RuntimeMode.LOCAL_COMMAND
        return await ear(audio)

    runtime, _, _ = _runtime(tmp_path, listen, transcript="", asleep=asleep)
    runtime._WAKE_NAME_REST_S = 0.01
    runtime._name_ear_audio = None
    activations: list[str] = []

    async def activate(reason: str) -> bool:
        activations.append(reason)
        return True

    class Detector:
        def reset(self) -> None: ...

        def process_audio(self, _pcm: bytes, _rate: int) -> WakeWordDetection:
            return WakeWordDetection("richie", "", True, True, "acoustic", 0.0, None, 0.29, near=True)

    runtime._acoustic_wake_detector = Detector()
    runtime.activate = activate
    try:
        await runtime._observe_acoustic_frame((RATE, np.full(RATE, 9, dtype=np.int16)), runtime._acoustic_epoch)
        await asyncio.sleep(0.1)
        assert len(heard) == looks and activations == ["acoustic_wake"] * wakes
        assert (runtime._name_ear_audio is not None) is wakes
    finally:
        await runtime.close()
