import stat
from types import SimpleNamespace
from typing import Any
from pathlib import Path

import numpy as np
import pytest

from reachy_mini_conversation_app import voice_identity, whatsapp_calls
from reachy_mini_conversation_app.voice_identity import (
    KEEP_S,
    MODEL_ID,
    SAMPLE_RATE,
    MATCH_THRESHOLD,
    VoiceIdentity,
    fbank,
    load_voices,
    save_voices,
)


def _unit(*values: float) -> np.ndarray:
    vector = np.zeros(256, dtype=np.float32)
    vector[: len(values)] = values
    return vector / np.linalg.norm(vector)


EDUARDO = _unit(1.0, 0.0, 0.0)
ADRIANA = _unit(0.0, 1.0, 0.0)
KID = _unit(0.0, 0.0, 1.0)
PARENTS = frozenset({"eduardo", "adriana"})


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Embedder:
    """Returns a fixed voiceprint and remembers how much speech it was given."""

    def __init__(self, vector: np.ndarray) -> None:
        self.vector, self.lengths = vector, []

    def __call__(self, pcm: np.ndarray) -> np.ndarray:
        self.lengths.append(len(pcm) / SAMPLE_RATE)
        return self.vector


@pytest.fixture
def voices(tmp_path: Path) -> Path:
    """Eduardo's and Adriana's voiceprints in a fresh voices folder."""
    path = tmp_path / "voices" / "voices.json"
    save_voices(path, {"eduardo": ("Eduardo", EDUARDO, 26), "adriana": ("Adriana", ADRIANA, 38)})
    return path


def _service(voices: Path, vector: np.ndarray) -> tuple[VoiceIdentity, _Embedder, _Clock]:
    clock, embedder = _Clock(), _Embedder(vector)
    return VoiceIdentity(voices, embedder=embedder, clock=clock), embedder, clock


def _play(service: VoiceIdentity, clock: _Clock, seconds: float, *, loud: bool, rate: int = SAMPLE_RATE) -> None:
    """Feed ``seconds`` of speech-like noise (or near silence) in 20 ms frames, advancing the clock."""
    rng = np.random.default_rng(1)
    for _ in range(round(seconds / 0.02)):
        size = int(rate * 0.02)
        audio = rng.normal(0, 3000 if loud else 3, size).clip(-32000, 32000).astype(np.int16)
        service.feed((rate, audio))
        clock.now += 0.02


def test_a_parent_who_just_spoke_is_recognized(voices: Path) -> None:
    """Adriana asked across the room: her voice matches, so she passes."""
    service, embedder, clock = _service(voices, ADRIANA)
    _play(service, clock, 1.0, loud=False)
    _play(service, clock, 2.5, loud=True)
    _play(service, clock, 1.0, loud=False)
    match = service.who_spoke(PARENTS)
    assert match is not None and match.person_id == "adriana" and match.score == pytest.approx(1.0)
    assert embedder.lengths and 2.0 < embedder.lengths[-1] < 3.2


def test_a_kid_does_not_pass(voices: Path) -> None:
    """A voice unlike either parent's scores below the threshold: refused."""
    service, _, clock = _service(voices, KID)
    _play(service, clock, 1.0, loud=False)
    _play(service, clock, 2.5, loud=True)
    _play(service, clock, 0.5, loud=False)
    assert service.who_spoke(PARENTS) is None


def test_an_enrolled_voice_that_is_not_allowed_does_not_pass(voices: Path) -> None:
    """Eduardo's voice where only Adriana is allowed: refused."""
    service, _, clock = _service(voices, EDUARDO)
    _play(service, clock, 1.0, loud=False)
    _play(service, clock, 2.0, loud=True)
    _play(service, clock, 0.5, loud=False)
    assert service.who_spoke(frozenset({"adriana"})) is None


def test_reachy_s_own_voice_is_not_a_parent_s(voices: Path) -> None:
    """Speech while his speaker plays (and its echo) is skipped, leaving nothing to check."""
    service, embedder, clock = _service(voices, EDUARDO)
    service.own_voice_until = lambda: clock.now + 0.02
    _play(service, clock, 1.0, loud=False)
    _play(service, clock, 2.0, loud=True)
    service.own_voice_until = lambda: 0.0
    _play(service, clock, 1.0, loud=False)
    assert service.who_spoke(PARENTS) is None and embedder.lengths == []


def test_too_little_speech_is_not_checked(voices: Path) -> None:
    """A word or two is too short to tell voices apart: the camera decides."""
    service, embedder, clock = _service(voices, EDUARDO)
    _play(service, clock, 1.0, loud=False)
    _play(service, clock, 0.5, loud=True)
    _play(service, clock, 1.0, loud=False)
    assert service.who_spoke(PARENTS) is None and embedder.lengths == []


def test_a_kid_talking_straight_after_a_parent_is_refused(voices: Path) -> None:
    """Eduardo asks, a kid carries on without a pause: the end of the utterance is the kid's, so refused."""
    clock = _Clock()

    def by_loudness(pcm: np.ndarray) -> np.ndarray:
        loud = np.abs(pcm.astype(np.float32)).reshape(-1, 160).mean(1) > 1500
        return EDUARDO if loud.mean() > 0.5 else KID  # loud = Eduardo, softer = the kid

    service = VoiceIdentity(voices, embedder=by_loudness, clock=clock)
    rng = np.random.default_rng(2)
    for seconds, level in ((1.0, 3), (3.0, 3000), (1.5, 1200), (0.5, 3)):
        for _ in range(round(seconds / 0.02)):
            service.feed((SAMPLE_RATE, rng.normal(0, level, 320).astype(np.int16)))
            clock.now += 0.02
    assert by_loudness(np.concatenate([c for _, c, _ in service._chunks])[-16000 * 5 :]) is EDUARDO
    assert service.who_spoke(PARENTS) is None


def test_only_the_last_thing_said_is_checked(voices: Path) -> None:
    """Two utterances with a pause between: only the later one is embedded."""
    service, embedder, clock = _service(voices, EDUARDO)
    _play(service, clock, 1.0, loud=False)
    _play(service, clock, 3.0, loud=True)
    _play(service, clock, 2.0, loud=False)
    _play(service, clock, 1.5, loud=True)
    _play(service, clock, 0.5, loud=False)
    assert service.who_spoke(PARENTS) is not None
    assert 1.2 < embedder.lengths[-1] < 2.0


def test_a_click_after_the_request_does_not_hide_it(voices: Path) -> None:
    """2026-12-03: 30 ms knocks in the 5 s before the tool call left 'no clear speech'; the sentence counts."""
    service, embedder, clock = _service(voices, EDUARDO)
    _play(service, clock, 1.0, loud=False)
    _play(service, clock, 3.0, loud=True)
    for _ in range(3):
        _play(service, clock, 1.5, loud=False)
        _play(service, clock, 0.04, loud=True)
    _play(service, clock, 0.5, loud=False)
    match = service.who_spoke(PARENTS)
    assert match is not None and match.person_id == "eduardo"
    assert 2.5 < embedder.lengths[0] < 3.5


def test_a_short_word_after_a_parent_is_still_the_last_thing_said(voices: Path) -> None:
    """Eduardo asks, then a kid shouts '¡sí!': too short to check, so the camera decides, not Eduardo's voice."""
    service, embedder, clock = _service(voices, EDUARDO)
    _play(service, clock, 1.0, loud=False)
    _play(service, clock, 3.0, loud=True)
    _play(service, clock, 1.5, loud=False)
    _play(service, clock, 0.5, loud=True)
    _play(service, clock, 0.5, loud=False)
    assert service.who_spoke(PARENTS) is None and embedder.lengths == []


def test_old_speech_is_forgotten(voices: Path) -> None:
    """Only the last few seconds are kept in memory: speech from long ago passes nobody."""
    service, embedder, clock = _service(voices, EDUARDO)
    _play(service, clock, 2.0, loud=True)
    _play(service, clock, KEEP_S + 1, loud=False)
    assert service.who_spoke(PARENTS) is None and embedder.lengths == []
    assert sum(len(pcm) for _, pcm, _ in service._chunks) <= (KEEP_S + 0.1) * SAMPLE_RATE


def test_frames_at_another_rate_are_resampled(voices: Path) -> None:
    """24 kHz frames are kept at 16 kHz."""
    service, embedder, clock = _service(voices, ADRIANA)
    _play(service, clock, 1.0, loud=False, rate=24_000)
    _play(service, clock, 2.0, loud=True, rate=24_000)
    _play(service, clock, 1.0, loud=False, rate=24_000)
    assert service.who_spoke(PARENTS) is not None and 1.6 < embedder.lengths[-1] < 2.6


def test_nothing_from_the_room_is_written(voices: Path) -> None:
    """The room's audio stays in memory: the voices folder holds only the voiceprints."""
    service, _, clock = _service(voices, ADRIANA)
    _play(service, clock, 3.0, loud=True)
    service.who_spoke(PARENTS)
    assert [p.name for p in voices.parent.iterdir()] == ["voices.json"]


def test_voiceprints_are_private_and_round_trip(voices: Path) -> None:
    """Saved 0600 in a 0700 folder; read back as unit vectors under the same names."""
    assert stat.S_IMODE(voices.stat().st_mode) == 0o600
    assert stat.S_IMODE(voices.parent.stat().st_mode) == 0o700
    loaded = load_voices(voices)
    assert sorted(loaded) == ["adriana", "eduardo"] and loaded["eduardo"][0] == "Eduardo"
    assert float(loaded["adriana"][1] @ ADRIANA) == pytest.approx(1.0)


def test_another_model_s_voiceprints_are_ignored(tmp_path: Path) -> None:
    """Voiceprints from a different model would score nonsense: none are used, so nobody passes by voice."""
    path = tmp_path / "voices.json"
    path.write_text('{"version": 1, "model": "other", "people": [{"person_id": "eduardo", "embedding": [1]}]}')
    assert load_voices(path) == {} and not VoiceIdentity(path, embedder=_Embedder(EDUARDO)).enrolled
    assert load_voices(tmp_path / "missing.json") == {} and MODEL_ID in voice_identity.MODEL_REPO


def test_a_model_failure_refuses_by_voice(voices: Path) -> None:
    """If the model cannot run, the voice check passes nobody (the camera still can)."""

    def broken(pcm: np.ndarray) -> np.ndarray:
        raise RuntimeError("no model")

    clock = _Clock()
    service = VoiceIdentity(voices, embedder=broken, clock=clock)
    _play(service, clock, 2.0, loud=True)
    _play(service, clock, 0.5, loud=False)
    assert service.who_spoke(PARENTS) is None


def test_fbank_is_kaldi_shaped() -> None:
    """One second gives 98 frames of 80 bins; silence and noise differ."""
    rng = np.random.default_rng(0)
    noise = fbank(rng.normal(0, 3000, SAMPLE_RATE).astype(np.int16))
    quiet = fbank(np.zeros(SAMPLE_RATE, dtype=np.int16))
    assert noise.shape == (98, 80) and quiet.shape == (98, 80) and noise.mean() > quiet.mean() + 10
    assert fbank(np.zeros(100, dtype=np.int16)).shape == (0, 80)


def test_the_threshold_is_the_measured_one() -> None:
    """0.40 let both parents through 88% of the time and no kid-only clip in the 2026-12-02 test."""
    assert MATCH_THRESHOLD == 0.40


# The adults-only check


class _Faces:
    def __init__(self, *person_ids: str) -> None:
        self.person_ids, self.looks = person_ids, 0

    def identify_now(self) -> list[Any]:
        self.looks += 1
        return [SimpleNamespace(person_id=person_id) for person_id in self.person_ids]


class _Voice:
    def __init__(self, person_id: str | None) -> None:
        self.person_id = person_id

    def who_spoke(self, allowed: frozenset[str]) -> Any:
        return SimpleNamespace(person_id=self.person_id) if self.person_id in allowed else None


@pytest.mark.asyncio
async def test_a_parent_heard_passes_without_the_camera() -> None:
    """Eduardo asking from across the room: his voice is enough, and the camera is not even asked."""
    faces = _Faces()
    person = await whatsapp_calls.allowed_person_in_front(faces, PARENTS, 0.05, 0.01, voice=_Voice("eduardo"))
    assert person == "eduardo" and faces.looks == 0


@pytest.mark.asyncio
async def test_when_the_voice_is_not_a_parent_s_the_camera_still_can_pass_them() -> None:
    """Voice unsure (or a kid's): the camera looks as before and sees Adriana."""
    faces = _Faces("adriana")
    assert await whatsapp_calls.allowed_person_in_front(faces, PARENTS, 0.05, 0.01, voice=_Voice(None)) == "adriana"


@pytest.mark.asyncio
async def test_a_kid_neither_heard_nor_seen_as_a_parent_is_refused() -> None:
    """Kid's voice, kid's face: refused."""
    faces = _Faces("enzo")
    assert await whatsapp_calls.allowed_person_in_front(faces, PARENTS, 0.05, 0.01, voice=_Voice("enzo")) is None


@pytest.mark.asyncio
async def test_voice_works_without_face_recognition() -> None:
    """Camera recognition off: a parent's voice still passes, anyone else is refused."""
    assert await whatsapp_calls.allowed_person_in_front(None, PARENTS, 0.05, 0.01, voice=_Voice("adriana"))
    assert await whatsapp_calls.allowed_person_in_front(None, PARENTS, 0.05, 0.01, voice=_Voice(None)) is None
