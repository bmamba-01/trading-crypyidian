"""Kiểm thử CRY-275 (WP-04D): đăng ký Telegram HTTPS setWebhook, IP allowlist & secret."""

from __future__ import annotations

import hmac
import json
from dataclasses import asdict, dataclass

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from trading_bot.config.settings import AppSettings
from trading_bot.observability.redaction import contains_secret_canary
from trading_bot.telegram.webhook import SECRET_HEADER
from trading_bot.telegram.webhook import router as telegram_router
from trading_bot.telegram.webhook_registration import (
    build_set_webhook_payload,
    is_telegram_source_ip,
    register_telegram_webhook,
    validate_telegram_secret_token,
    validate_telegram_webhook_url,
)

VALID_SECRET = "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"
VALID_URL = "https://admin.crypidian.io/api/v1/telegram/webhook"


@dataclass
class _StubWebhookService:
    secret: str = VALID_SECRET

    def verify_secret(self, header_value: str | None) -> bool:
        if not header_value:
            return False
        return hmac.compare_digest(header_value, self.secret)

    async def process(self, update: dict[str, object]) -> str:
        del update
        return "ok"


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://admin.crypidian.io/api/v1/telegram/webhook",
        "https://localhost/api/v1/telegram/webhook",
        "https://admin.crypidian.io/api/v1/telegram/webhook?token=abc",
        "https://admin.crypidian.io/wrong/path",
    ],
)
def test_validate_telegram_webhook_url_rejects_unsafe_urls(bad_url: str) -> None:
    """Chặn HTTP, localhost, query string và đường dẫn sai cho webhook Telegram."""
    with pytest.raises(
        ValueError, match="HTTPS|query|path|localhost|nội bộ|/api/v1/telegram/webhook"
    ):
        validate_telegram_webhook_url(bad_url)


def test_validate_secret_and_source_ip_allowlist() -> None:
    """Kiểm tra secret >= 32 ký tự và dải IP Telegram chính thức."""
    with pytest.raises(ValueError, match="secret_token"):
        validate_telegram_secret_token("short-secret")
    assert validate_telegram_secret_token(VALID_SECRET) == VALID_SECRET

    assert is_telegram_source_ip("149.154.160.15") is True
    assert is_telegram_source_ip("91.108.4.25") is True
    assert is_telegram_source_ip("::ffff:149.154.167.220") is True
    assert is_telegram_source_ip("203.0.113.50") is False
    assert is_telegram_source_ip("127.0.0.1", allow_loopback=False) is False
    assert is_telegram_source_ip("127.0.0.1", allow_loopback=True) is True


@pytest.mark.asyncio
async def test_register_telegram_webhook_sends_https_payload_without_exposing_secrets() -> None:
    """register_telegram_webhook gọi setWebhook chuẩn và không lộ token trong kết quả."""
    captured: dict[str, object] = {}

    def _handler(request: httpx2.Request) -> httpx2.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx2.Response(200, json={"ok": True, "description": "Webhook was set"})

    transport = httpx2.MockTransport(_handler)
    async with httpx2.AsyncClient(transport=transport) as client:
        res = await register_telegram_webhook(
            bot_token="12345678:" + "AAFakeBotTokenForUnitTest1234567890",
            webhook_url=VALID_URL,
            secret_token=VALID_SECRET,
            client=client,
        )

    assert res.ok is True
    assert res.webhook_url == VALID_URL
    assert not contains_secret_canary(
        asdict(res), ("AAFakeBotTokenForUnitTest1234567890", VALID_SECRET)
    )
    assert captured["body"] == build_set_webhook_payload(
        webhook_url=VALID_URL, secret_token=VALID_SECRET
    )


def test_webhook_route_rejects_bad_secret_and_foreign_ip_when_enforced() -> None:
    """Route /api/v1/telegram/webhook từ chối header sai (401) và IP lạ (403) khi bật allowlist."""
    app = FastAPI()
    app.state.telegram_webhook = _StubWebhookService()
    app.state.settings = AppSettings(
        app_env="local",
        telegram_webhook_enforce_ip_allowlist=False,
        _env_file=None,
    )
    app.include_router(telegram_router)
    client = TestClient(app)

    bad_secret = client.post(
        "/api/v1/telegram/webhook",
        headers={SECRET_HEADER: "wrong-secret"},
        json={"update_id": 100},
    )
    assert bad_secret.status_code == 401

    ok_local = client.post(
        "/api/v1/telegram/webhook",
        headers={SECRET_HEADER: VALID_SECRET},
        json={"update_id": 101},
    )
    assert ok_local.status_code == 200

    # Khi bật allowlist IP Telegram trên môi trường triển khai, IP ngoài dải bị chặn 403.
    app.state.settings = AppSettings(
        app_env="local",
        telegram_webhook_enforce_ip_allowlist=True,
        _env_file=None,
    )
    foreign_ip = client.post(
        "/api/v1/telegram/webhook",
        headers={SECRET_HEADER: VALID_SECRET},
        json={"update_id": 102},
    )
    assert foreign_ip.status_code == 403
