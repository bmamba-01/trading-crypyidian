"""Engine AI Analyst gọi trực tiếp HTTP API (Google Gemini API và OpenAI-compatible API).

Bổ sung cho CLI agent (Claude/Codex) để hệ thống có thể phân tích Run Report bằng
``GEMINI_API_KEY`` hoặc ``OPENAI_API_KEY`` / endpoint tương thích ``/v1/chat/completions``
(bao gồm proxy local hoặc gateway chuẩn OpenAI) mà không phụ thuộc phiên đăng nhập CLI.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

from trading_bot.ports.analyst import AnalysisRequest, AnalysisResult

HttpTransport = Callable[[str, dict[str, str], dict[str, Any], float], tuple[int, str]]

DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_OPENAI_MODEL = "gpt-4.1"


def _urllib_post_json(
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    timeout: float,
) -> tuple[int, str]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        return int(exc.code), detail
    except urllib.error.URLError as exc:
        return 0, str(exc.reason)


def _parse_json_object(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 3 and lines[-1].strip() == "```":
            stripped = "\n".join(lines[1:-1]).strip()
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError, TypeError:
        return None
    return parsed if isinstance(parsed, dict) else None


class GeminiApiEngine:
    """Gọi trực tiếp Google Gemini API (``generateContent`` với JSON Schema)."""

    name = "gemini-api"

    def __init__(
        self,
        api_key: str,
        *,
        model: str | None = None,
        base_url: str = "https://generativelanguage.googleapis.com/v1beta",
        transport: HttpTransport = _urllib_post_json,
    ) -> None:
        cleaned = api_key.strip()
        if not cleaned:
            raise ValueError("Gemini API key không được để trống.")
        self._api_key = cleaned
        self._model = (model or DEFAULT_GEMINI_MODEL).strip()
        self._base_url = base_url.rstrip("/")
        self._transport = transport

    def analyze(self, request: AnalysisRequest) -> AnalysisResult:
        url = f"{self._base_url}/models/{self._model}:generateContent"
        body: dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": request.prompt}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseJsonSchema": dict(request.schema),
            },
        }
        status, raw = self._transport(
            url,
            {"x-goog-api-key": self._api_key},
            body,
            request.timeout_seconds,
        )
        if status != 200:
            return AnalysisResult(
                engine=self.name,
                structured_output=None,
                raw_stdout=raw,
                session_id=request.session_id,
                exit_code=status or -1,
                model=self._model,
                error=f"HTTP_{status}" if status else "NETWORK_ERROR",
            )
        payload = _parse_json_object(raw)
        structured = _extract_gemini_json(payload)
        usage = _extract_gemini_usage(payload)
        return AnalysisResult(
            engine=self.name,
            structured_output=structured,
            raw_stdout=raw,
            session_id=request.session_id,
            exit_code=0 if structured is not None else 1,
            model=self._model,
            usage=usage,
            error=None if structured is not None else "NO_STRUCTURED_OUTPUT",
        )


def _extract_gemini_json(payload: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not payload:
        return None
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return None
    content = candidates[0].get("content") if isinstance(candidates[0], Mapping) else None
    parts = content.get("parts") if isinstance(content, Mapping) else None
    if not isinstance(parts, list):
        return None
    for part in parts:
        if isinstance(part, Mapping) and isinstance(part.get("text"), str):
            parsed = _parse_json_object(part["text"])
            if parsed is not None:
                return parsed
    return None


def _extract_gemini_usage(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    if not payload:
        return {}
    meta = payload.get("usageMetadata")
    if not isinstance(meta, Mapping):
        return {}
    usage: dict[str, Any] = {}
    if meta.get("promptTokenCount") is not None:
        usage["prompt_tokens"] = meta["promptTokenCount"]
    if meta.get("candidatesTokenCount") is not None:
        usage["completion_tokens"] = meta["candidatesTokenCount"]
    return usage


class OpenAICompatibleEngine:
    """Gọi OpenAI hoặc endpoint tương thích ``/v1/chat/completions`` (JSON Schema)."""

    name = "openai-api"

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_OPENAI_BASE_URL,
        model: str | None = None,
        transport: HttpTransport = _urllib_post_json,
    ) -> None:
        cleaned = api_key.strip()
        if not cleaned:
            raise ValueError("OpenAI API key không được để trống.")
        self._api_key = cleaned
        self._base_url = base_url.rstrip("/")
        self._model = (model or DEFAULT_OPENAI_MODEL).strip()
        self._transport = transport

    def analyze(self, request: AnalysisRequest) -> AnalysisResult:
        url = f"{self._base_url}/chat/completions"
        body: dict[str, Any] = {
            "model": self._model,
            "messages": [{"role": "user", "content": request.prompt}],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "crypidian_analyst_output",
                    "strict": True,
                    "schema": dict(request.schema),
                },
            },
        }
        status, raw = self._transport(
            url,
            {"Authorization": f"Bearer {self._api_key}"},
            body,
            request.timeout_seconds,
        )
        if status != 200:
            return AnalysisResult(
                engine=self.name,
                structured_output=None,
                raw_stdout=raw,
                session_id=request.session_id,
                exit_code=status or -1,
                model=self._model,
                error=f"HTTP_{status}" if status else "NETWORK_ERROR",
            )
        payload = _parse_json_object(raw)
        structured = _extract_openai_json(payload)
        usage = (
            dict(payload["usage"]) if payload and isinstance(payload.get("usage"), Mapping) else {}
        )
        resp_id = str(payload.get("id")) if payload and payload.get("id") else request.session_id
        model_used = (
            str(payload.get("model"))
            if payload and isinstance(payload.get("model"), str)
            else self._model
        )
        return AnalysisResult(
            engine=self.name,
            structured_output=structured,
            raw_stdout=raw,
            session_id=resp_id,
            exit_code=0 if structured is not None else 1,
            model=model_used,
            usage=usage,
            error=None if structured is not None else "NO_STRUCTURED_OUTPUT",
        )


def _extract_openai_json(payload: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not payload:
        return None
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    msg = choices[0].get("message") if isinstance(choices[0], Mapping) else None
    content = msg.get("content") if isinstance(msg, Mapping) else None
    if isinstance(content, str):
        return _parse_json_object(content)
    return None
