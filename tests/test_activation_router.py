"""Tests for the multimodal ActivationRouter (skill pre-loading, eager camera, young-child detection)."""

import json
from typing import Any

import httpx
import pytest

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies
from reachy_mini_conversation_app.activation_router import ActivationRouter, ActivationDecision, format_routing_note


class _FakeTvTool(Tool):
    name = "tv"
    description = "Control the living room TV."
    parameters_schema = {
        "type": "object",
        "properties": {"action": {"type": "string", "enum": ["on", "off", "volume_up"]}},
        "required": ["action"],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True}


@pytest.mark.asyncio
async def test_activation_router_preloads_skill_camera_and_child_flags() -> None:
    """Confident skill, needs_camera, and young_child signals are returned and formatted into initial_context."""
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "answers": {
                    "skill": {"type": "choice", "choice": "tv", "probabilities": {"tv": 0.92, "none": 0.08}},
                    "needs_camera": {"type": "noul", "noul": 0.85},
                    "young_child": {"type": "noul", "noul": 0.90},
                },
                "usage": {"total_input_tokens": 180},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        router = ActivationRouter(
            api_key="test-key",
            recent_audio=lambda seconds: b"wav-bytes",
            enabled_skills=lambda: ["tv", "remember"],
            client=client,
        )
        decision = await router.route("Richi mira esto y pon YouTube en la tele")

    assert decision == ActivationDecision(skill="tv", needs_camera=True, young_child=True)
    assert [p["type"] for p in seen[0]["input"]] == ["text", "audio"]

    note = format_routing_note(decision, tools={"tv": _FakeTvTool()})
    assert "Pre-loaded skill `tv`" in note
    assert "Control the living room TV." in note
    assert "Camera note:" in note
    assert "Audience note:" in note


@pytest.mark.asyncio
async def test_activation_router_ignores_low_confidence_and_errors() -> None:
    """Low-confidence picks and HTTP errors return an empty ActivationDecision without raising."""
    low_conf = httpx.MockTransport(
        lambda _: httpx.Response(
            200,
            json={
                "answers": {
                    "skill": {"type": "choice", "choice": "tv", "probabilities": {"tv": 0.45, "none": 0.55}},
                    "needs_camera": {"type": "noul", "noul": 0.20},
                    "young_child": {"type": "noul", "noul": 0.30},
                },
                "usage": {"total_input_tokens": 100},
            },
        )
    )
    async with httpx.AsyncClient(transport=low_conf) as client:
        router = ActivationRouter(api_key="test-key", enabled_skills=lambda: ["tv"], client=client)
        assert await router.route("what time is it") == ActivationDecision()

    err_transport = httpx.MockTransport(lambda _: httpx.Response(503, text="busy"))
    async with httpx.AsyncClient(transport=err_transport) as client:
        router = ActivationRouter(api_key="test-key", enabled_skills=lambda: ["tv"], client=client)
        assert await router.route("turn on the tv") == ActivationDecision()
