from __future__ import annotations

import time
from types import SimpleNamespace

from hbot.ai.gemini_client import GeminiBrain
from hbot.config import Settings


class _StubModels:
    def __init__(self, responses: dict[str, object]):
        self._responses = responses
        self.calls: list[str] = []

    def generate_content(self, *, model: str, contents: str, config: object) -> object:
        self.calls.append(model)
        val = self._responses[model]
        if callable(val):
            return val()
        if isinstance(val, Exception):
            raise val
        return SimpleNamespace(text=val)


def test_call_json_falls_back_and_strips_markdown_fence():
    settings = Settings(
        _env_file=None,
        gemini_api_key="",
        gemini_pro_model="gemini-3.8-flash",
        gemini_fallback_model="gemini-3.5-flash-lite",
    )
    brain = GeminiBrain(settings)
    stub = _StubModels(
        {
            "gemini-3.8-flash": RuntimeError("503 UNAVAILABLE"),
            "gemini-3.5-flash-lite": '```json\n{"regime":"RANGING","confidence":0.72}\n```',
        }
    )
    brain.client = SimpleNamespace(models=stub)

    result = brain._call_json("gemini-3.8-flash", "test prompt", timeout_sec=5.0)
    assert stub.calls == ["gemini-3.8-flash", "gemini-3.5-flash-lite"]
    assert result == {"regime": "RANGING", "confidence": 0.72}


def test_call_json_timeout_returns_promptly_without_blocking():
    def _slow():
        time.sleep(2.0)
        return SimpleNamespace(text='{"regime":"TRENDING_UP"}')

    settings = Settings(
        _env_file=None,
        gemini_api_key="",
        gemini_pro_model="slow-model",
        gemini_fallback_model="fast-model",
    )
    brain = GeminiBrain(settings)
    stub = _StubModels(
        {
            "slow-model": _slow,
            "fast-model": '{"regime":"RANGING","confidence":0.8}',
        }
    )
    brain.client = SimpleNamespace(models=stub)

    t0 = time.monotonic()
    result = brain._call_json("slow-model", "test prompt", timeout_sec=0.15)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.8
    assert stub.calls == ["slow-model", "fast-model"]
    assert result == {"regime": "RANGING", "confidence": 0.8}
