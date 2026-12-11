"""Đăng ký Telegram HTTPS setWebhook, kiểm tra dải IP Telegram & bảo vệ secret_token (CRY-275)."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx2

from trading_bot.observability.security_review import validate_public_fetch_url

# Dải IP chính thức của Telegram Bot API (tài liệu Telegram Bot API).
TELEGRAM_WEBHOOK_ALLOWED_CIDRS: tuple[str, ...] = (
    "149.154.160.0/20",
    "91.108.4.0/22",
)
TELEGRAM_WEBHOOK_PATH = "/api/v1/telegram/webhook"
_SECRET_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,256}$")


def validate_telegram_webhook_url(url: str) -> str:
    """Xác thực URL webhook Telegram: bắt buộc HTTPS công khai, đúng path và không có query."""
    cleaned = validate_public_fetch_url(url)
    parsed = urlparse(cleaned)
    if parsed.query or parsed.fragment:
        raise ValueError("URL webhook Telegram không được chứa query string hoặc fragment.")
    if not parsed.path.rstrip("/").endswith(TELEGRAM_WEBHOOK_PATH):
        raise ValueError(f"URL webhook Telegram phải trỏ tới {TELEGRAM_WEBHOOK_PATH}.")
    return cleaned


def validate_telegram_secret_token(secret_token: str) -> str:
    """Kiểm tra secret_token Telegram (>= 32 ký tự, chỉ gồm A-Za-z0-9_-)."""
    cleaned = secret_token.strip()
    if not _SECRET_TOKEN_RE.match(cleaned):
        raise ValueError("secret_token phải dài 32–256 ký tự và chỉ chứa A-Z, a-z, 0-9, _, -.")
    return cleaned


def build_set_webhook_payload(
    *,
    webhook_url: str,
    secret_token: str,
    max_connections: int = 40,
    drop_pending_updates: bool = False,
) -> dict[str, Any]:
    """Tạo payload chuẩn cho API `setWebhook` của Telegram."""
    if not 1 <= max_connections <= 100:
        raise ValueError("max_connections phải nằm trong khoảng 1..100.")
    return {
        "url": validate_telegram_webhook_url(webhook_url),
        "secret_token": validate_telegram_secret_token(secret_token),
        "allowed_updates": ["message", "callback_query"],
        "max_connections": max_connections,
        "drop_pending_updates": drop_pending_updates,
    }


def is_telegram_source_ip(
    client_ip: str,
    *,
    allowed_cidrs: Sequence[str] = TELEGRAM_WEBHOOK_ALLOWED_CIDRS,
    allow_loopback: bool = False,
) -> bool:
    """Kiểm tra IP nguồn có thuộc dải IP Telegram (hoặc loopback nếu local test)."""
    cleaned = client_ip.strip()
    if not cleaned:
        return False
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if allow_loopback and addr.is_loopback:
        return True
    for cidr in allowed_cidrs:
        net = ipaddress.ip_network(cidr, strict=False)
        if addr in net:
            return True
    return False


@dataclass(frozen=True, slots=True)
class WebhookRegistrationResult:
    """Kết quả gọi `setWebhook`, tuyệt đối không chứa bot_token hay secret_token."""

    ok: bool
    webhook_url: str
    description: str


async def register_telegram_webhook(
    *,
    bot_token: str,
    webhook_url: str,
    secret_token: str,
    api_base_url: str = "https://api.telegram.org",
    max_connections: int = 40,
    drop_pending_updates: bool = False,
    timeout_seconds: float = 10.0,
    client: httpx2.AsyncClient | None = None,
) -> WebhookRegistrationResult:
    """Gọi Telegram Bot API `setWebhook` qua HTTPS; không ghi token vào log hoặc kết quả."""
    clean_bot_token = bot_token.strip()
    if ":" not in clean_bot_token:
        raise ValueError("bot_token Telegram không hợp lệ.")
    payload = build_set_webhook_payload(
        webhook_url=webhook_url,
        secret_token=secret_token,
        max_connections=max_connections,
        drop_pending_updates=drop_pending_updates,
    )
    endpoint = f"{api_base_url.rstrip('/')}/bot{clean_bot_token}/setWebhook"

    owns_client = client is None
    active_client = client or httpx2.AsyncClient(timeout=timeout_seconds)
    try:
        response = await active_client.post(endpoint, json=payload)
        response.raise_for_status()
        body = response.json()
    finally:
        if owns_client:
            await active_client.aclose()

    ok = bool(isinstance(body, dict) and body.get("ok"))
    description = str(body.get("description", "")) if isinstance(body, dict) else ""
    if not ok:
        raise RuntimeError(f"Telegram setWebhook từ chối: {description or 'unknown_error'}")
    return WebhookRegistrationResult(
        ok=True,
        webhook_url=str(payload["url"]),
        description=description or "Webhook was set",
    )
