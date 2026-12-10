"""Playwright E2E cho CRY-273: /admin/settings và /admin/secrets trên mobile & desktop."""

from __future__ import annotations

import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from playwright.sync_api import expect, sync_playwright

from tests.e2e.csp_harness import (
    browser_violations,  # noqa: F401 - fixture nạp qua usefixtures
    install_security_headers,
    watch_browser_violations,
)
from trading_bot.admin.governance_web_router import router as governance_web_router
from trading_bot.auth.cookies import SESSION_COOKIE_BASE_NAME
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity
from trading_bot.config.settings import AppSettings

pytestmark = pytest.mark.usefixtures("browser_violations")

WORKSPACE_ID = UUID("11111111-1111-1111-1111-111111111111")
V1_ID = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
V2_ID = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
SEC_ID = UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")
SESSION_COOKIE = "cry273-e2e-session"
CSRF_TOKEN = "csrf-cry273-e2e"


@dataclass
class _StubAuthService:
    async def authenticate(self, cookie_value: str | None) -> AuthIdentity:
        if cookie_value != SESSION_COOKIE:
            raise AuthenticationFailure(401, "Phiên không hợp lệ")
        principal = Principal(
            workspace_id=WORKSPACE_ID,
            user_id=UUID("22222222-2222-2222-2222-222222222222"),
            membership_id=UUID("33333333-3333-3333-3333-333333333333"),
            roles=frozenset({Role.OWNER}),
            session_id=uuid4(),
            mfa_verified_at=datetime.now(UTC),
            mfa_method=MfaMethod.TOTP,
        )
        return AuthIdentity(email="owner@crypidian.local", principal=principal)

    async def issue_csrf_token(self, cookie_value: str | None) -> str:
        await self.authenticate(cookie_value)
        return CSRF_TOKEN

    async def verify_csrf(self, cookie_value: str | None, csrf_token: str | None) -> None:
        await self.authenticate(cookie_value)
        if csrf_token != CSRF_TOKEN:
            raise AuthenticationFailure(403, "Mã CSRF không hợp lệ")


@dataclass
class _StubSettingsService:
    versions: list[dict[str, object]] = field(
        default_factory=lambda: [
            {
                "id": str(V1_ID),
                "version": 1,
                "status": "PUBLISHED",
                "revision": 1,
                "published_at": "2026-12-03T10:00:00+00:00",
                "settings": {"trading_mode": "PAPER"},
            },
            {
                "id": str(V2_ID),
                "version": 2,
                "status": "DRAFT",
                "revision": 1,
                "published_at": None,
                "settings": {"trading_mode": "PAPER"},
            },
        ]
    )

    async def get_current(self, principal: Principal) -> dict[str, object] | None:
        del principal
        return self.versions[0]

    async def list_versions(self, principal: Principal) -> list[dict[str, object]]:
        del principal
        return list(self.versions)

    async def create_draft(
        self,
        principal: Principal,
        *,
        settings: object | None,
        expected_parent_version_id: UUID | None,
    ) -> dict[str, object]:
        del principal, settings, expected_parent_version_id
        new_ver = {
            "id": str(uuid4()),
            "version": len(self.versions) + 1,
            "status": "DRAFT",
            "revision": 1,
            "published_at": None,
        }
        self.versions.append(new_ver)
        return new_ver


@dataclass
class _StubSecretService:
    items: list[dict[str, object]] = field(
        default_factory=lambda: [
            {
                "id": str(SEC_ID),
                "provider": "ENV_FILE",
                "reference_key": "binance-demo-key-v1",
                "status": "ACTIVE",
                "created_at_text": "03/12 10:00",
            }
        ]
    )

    async def list_secret_references(self, workspace_id: UUID) -> list[dict[str, object]]:
        del workspace_id
        return list(self.items)

    async def create_secret_reference(
        self,
        principal: Principal,
        *,
        provider: str,
        reference_key: str,
        reason: str,
    ) -> None:
        del principal, reason
        self.items.insert(
            0,
            {
                "id": str(uuid4()),
                "provider": provider,
                "reference_key": reference_key,
                "status": "ACTIVE",
                "created_at_text": "10/12 15:30",
            },
        )

    async def rotate_secret(
        self,
        principal: Principal,
        *,
        secret_reference_id: UUID,
        new_reference_key: str,
        new_provider: str | None,
        reason: str,
    ) -> None:
        del principal, reason
        for item in self.items:
            if item["id"] == str(secret_reference_id):
                item["reference_key"] = new_reference_key
                if new_provider:
                    item["provider"] = new_provider


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _start_server() -> tuple[str, uvicorn.Server, threading.Thread]:
    app = FastAPI()
    app.state.auth_service = _StubAuthService()
    app.state.settings_admin_service = _StubSettingsService()
    app.state.secret_admin_web_service = _StubSecretService()
    app.state.settings = AppSettings(app_env="local", auth_test_totp_enabled=False, _env_file=None)
    app.state.templates = Jinja2Templates(directory="src/trading_bot/templates")
    app.mount("/static", StaticFiles(directory="src/trading_bot/static"), name="static")
    install_security_headers(app)
    app.include_router(governance_web_router)

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    return f"http://127.0.0.1:{port}", server, thread


def test_settings_and_secrets_pages_playwright() -> None:
    """Owner thao tác /admin/settings và /admin/secrets trên mobile 360x720."""
    base_url, server, thread = _start_server()
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            ctx = browser.new_context(viewport={"width": 360, "height": 720})
            ctx.add_cookies(
                [
                    {
                        "name": SESSION_COOKIE_BASE_NAME,
                        "value": SESSION_COOKIE,
                        "url": base_url,
                        "httpOnly": True,
                        "sameSite": "Strict",
                    }
                ]
            )
            page = ctx.new_page()
            watch_browser_violations(page)

            page.goto(f"{base_url}/admin/settings", wait_until="networkidle")
            expect(page.get_by_role("heading", name="Cấu hình gốc Workspace")).to_be_visible()
            overflow = page.evaluate(
                "() => document.documentElement.scrollWidth > window.innerWidth"
            )
            assert overflow is False

            page.get_by_role("button", name="Tạo bản nháp từ cấu hình hiện hành").click()
            expect(page.locator(".ops-alert--success")).to_contain_text(
                "Đã tạo bản nháp cấu hình v3"
            )

            page.goto(f"{base_url}/admin/secrets", wait_until="networkidle")
            expect(page.get_by_role("heading", name="Tham chiếu Khóa bí mật")).to_be_visible()
            overflow = page.evaluate(
                "() => document.documentElement.scrollWidth > window.innerWidth"
            )
            assert overflow is False

            page.get_by_label("Mã tham chiếu (reference_key)").fill("vault/crypidian/demo-e2e")
            page.get_by_label("Lý do tạo tham chiếu").fill("Thêm tham chiếu mới")
            page.get_by_role("button", name="Lưu tham chiếu khóa").click()
            expect(page.locator(".ops-alert--success")).to_contain_text("vault/crypidian/demo-e2e")

            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
