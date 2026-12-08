import json
import asyncio
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from reachy_mini_conversation_app.addressee_check import AddresseeCheck, GeminiAddresseeCheck


class _FakeResponses:
    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome
        self.requests: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.requests.append(kwargs)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return SimpleNamespace(output_text=self.outcome)


def _check(outcome: Any) -> tuple[AddresseeCheck, _FakeResponses]:
    responses = _FakeResponses(outcome)
    return AddresseeCheck(api_key="test", model="test-model", client=SimpleNamespace(responses=responses)), responses


@pytest.mark.asyncio
@pytest.mark.parametrize(("verdict", "expected"), [("yes", True), ("no", False), ("unsure", None)])
async def test_verdicts_map_to_true_false_or_unsure(verdict: str, expected: bool | None) -> None:
    """Only a clear "no" lets the runtime close early."""
    check, responses = _check(json.dumps({"to_reachy": verdict}))

    assert await check("It will be sunny tomorrow.", "ok so what should we have for dinner") is expected
    [request] = responses.requests
    assert request["model"] == "test-model" and request["store"] is False
    assert json.loads(request["input"]) == {
        "reachy_said": "It will be sunny tomorrow.",
        "people_said_after": "ok so what should we have for dinner",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [RuntimeError("down"), "not json", json.dumps({"other": 1})])
async def test_failures_count_as_unsure(outcome: Any) -> None:
    """A provider error or malformed answer never closes the conversation."""
    check, _ = _check(outcome)
    assert await check("Hi!", "hello there") is None


@pytest.mark.asyncio
async def test_long_text_is_trimmed_to_the_latest_part() -> None:
    """Only the most recent part of long speech is sent."""
    check, responses = _check(json.dumps({"to_reachy": "no"}))
    await check("a" * 2000, "b" * 1000 + "end")
    sent = json.loads(responses.requests[0]["input"])
    assert len(sent["reachy_said"]) == 800 and sent["people_said_after"].endswith("end")


@pytest.mark.asyncio
async def test_cancellation_propagates() -> None:
    """Closing the conversation cancels a check in flight."""

    class _Slow:
        async def create(self, **_kwargs: Any) -> Any:
            await asyncio.sleep(10)

    check = AddresseeCheck(api_key="test", model="m", client=SimpleNamespace(responses=_Slow()))
    task = asyncio.create_task(check("Hi!", "hello"))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def _gemini_transport(answers: dict[str, Any], seen: list[dict[str, Any]]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"answers": answers, "usage": {"total_input_tokens": 120}})

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_gemini_addressee_check_sends_multimodal_parts_and_closes_on_side_talk() -> None:
    """GeminiAddresseeCheck sends text, audio, and camera frame and returns False on confident 'no'."""
    seen: list[dict[str, Any]] = []
    answers = {
        "to_reachy": {"type": "choice", "choice": "no", "probabilities": {"yes": 0.08, "no": 0.86, "unsure": 0.06}},
        "tv_or_background": {"type": "noul", "noul": 0.10},
        "wrapping_up": {"type": "noul", "noul": 0.05},
    }
    async with httpx.AsyncClient(transport=_gemini_transport(answers, seen)) as client:
        check = GeminiAddresseeCheck(
            api_key="test-key",
            recent_audio=lambda seconds: b"wav-bytes",
            camera=lambda: b"jpg-bytes",
            client=client,
        )
        assert await check("It is 22 degrees.", "Hey Adriana did you pack Enzo's lunch?") is False

    part_types = [p["type"] for p in seen[0]["input"]]
    assert part_types == ["text", "audio", "image"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tv_p", "wrap_p", "expected"),
    [(0.82, 0.05, False), (0.10, 0.85, False), (0.10, 0.10, True)],
)
async def test_gemini_addressee_check_closes_on_tv_or_goodbye(
    tv_p: float, wrap_p: float, expected: bool | None
) -> None:
    """TV/background audio or a clear goodbye closes the session even if text looks ambiguous."""
    seen: list[dict[str, Any]] = []
    answers = {
        "to_reachy": {"type": "choice", "choice": "yes", "probabilities": {"yes": 0.70, "no": 0.15, "unsure": 0.15}},
        "tv_or_background": {"type": "noul", "noul": tv_p},
        "wrapping_up": {"type": "noul", "noul": wrap_p},
    }
    async with httpx.AsyncClient(transport=_gemini_transport(answers, seen)) as client:
        check = GeminiAddresseeCheck(api_key="test-key", client=client)
        assert await check("Done!", "ok thanks bye") is expected


@pytest.mark.asyncio
async def test_gemini_addressee_check_errors_return_none() -> None:
    """Network/API failures count as unsure (None) and never close the conversation."""
    transport = httpx.MockTransport(lambda _: httpx.Response(500, text="err"))
    async with httpx.AsyncClient(transport=transport) as client:
        check = GeminiAddresseeCheck(api_key="test-key", client=client)
        assert await check("Hi!", "hello") is None
