"""Unit test cho HTTP AI Analyst engines (Gemini API và OpenAI-compatible API)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from trading_bot.adapters.analyst.http_engines import (
    GeminiApiEngine,
    OpenAICompatibleEngine,
)
from trading_bot.ports.analyst import AnalysisRequest

SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["summary", "findings", "hypotheses", "proposals", "confidence"],
    "properties": {"summary": {"type": "string"}},
}


def _request() -> AnalysisRequest:
    return AnalysisRequest(
        topic_key="family:H03",
        prompt="Phân tích Run Report",
        schema=SCHEMA,
        timeout_seconds=30.0,
    )


def test_gemini_api_engine_parses_structured_json_and_hides_key() -> None:
    captured: dict[str, Any] = {}
    payload = {
        "summary": "H03 15m thua nhiều ở lệnh long.",
        "findings": [],
        "hypotheses": [],
        "proposals": [],
        "confidence": "medium",
    }

    def fake_transport(
        url: str,
        headers: dict[str, str],
        body: dict[str, Any],
        timeout: float,
    ) -> tuple[int, str]:
        captured["url"] = url
        captured["headers"] = headers
        captured["body"] = body
        captured["timeout"] = timeout
        return 200, json.dumps(
            {
                "candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}],
                "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 45},
            }
        )

    engine = GeminiApiEngine(
        api_key="test-gemini-secret-key",
        model="gemini-2.5-flash",
        transport=fake_transport,
    )
    res = engine.analyze(_request())

    assert res.engine == "gemini-api"
    assert res.exit_code == 0
    assert res.error is None
    assert res.structured_output == payload
    assert res.model == "gemini-2.5-flash"
    assert res.usage == {"prompt_tokens": 120, "completion_tokens": 45}
    assert "gemini-2.5-flash:generateContent" in captured["url"]
    assert captured["headers"]["x-goog-api-key"] == "test-gemini-secret-key"
    assert "test-gemini-secret-key" not in res.raw_stdout
    assert "test-gemini-secret-key" not in captured["url"]


def test_openai_compatible_engine_parses_structured_json_and_supports_custom_base_url() -> None:
    captured: dict[str, Any] = {}
    payload = {
        "summary": "H03 1h có lợi thế dương.",
        "findings": [],
        "hypotheses": [],
        "proposals": [],
        "confidence": "high",
    }

    def fake_transport(
        url: str,
        headers: dict[str, str],
        body: dict[str, Any],
        timeout: float,
    ) -> tuple[int, str]:
        captured["url"] = url
        captured["headers"] = headers
        captured["body"] = body
        return 200, json.dumps(
            {
                "id": "chatcmpl-123",
                "model": "gpt-5",
                "choices": [{"message": {"content": json.dumps(payload)}}],
                "usage": {"prompt_tokens": 200, "completion_tokens": 60},
            }
        )

    engine = OpenAICompatibleEngine(
        api_key="test-openai-secret",
        base_url="http://127.0.0.1:4000/v1",
        model="gpt-5",
        transport=fake_transport,
    )
    res = engine.analyze(_request())

    assert res.engine == "openai-api"
    assert res.exit_code == 0
    assert res.error is None
    assert res.structured_output == payload
    assert res.session_id == "chatcmpl-123"
    assert captured["url"] == "http://127.0.0.1:4000/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer test-openai-secret"
    assert captured["body"]["response_format"]["type"] == "json_schema"
    assert "test-openai-secret" not in res.raw_stdout


def test_http_engines_fail_closed_when_missing_api_key_or_http_error() -> None:
    with pytest.raises(ValueError, match="API key"):
        GeminiApiEngine(api_key="   ")

    def fail_transport(
        url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, str]:
        return 429, '{"error": {"message": "rate limited"}}'

    engine = OpenAICompatibleEngine(api_key="ok", transport=fail_transport)
    res = engine.analyze(_request())
    assert res.exit_code == 429
    assert res.structured_output is None
    assert res.error == "HTTP_429"
