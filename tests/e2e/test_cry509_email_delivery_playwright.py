"""Playwright E2E cho CRY-509: gửi email lời mời & đặt lại mật khẩu trên /admin/members."""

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
from trading_bot.admin.members_web_router import router as members_web_router
from trading_bot.auth.cookies import SESSION_COOKIE_BASE_NAME
from trading_bot.auth.email_delivery import AuthEmailService
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity
from trading_bot.auth.shared_limiter import SharedAuthRateLimiter
from trading_bot.config.settings import AppSettings

pytestmark = pytest.mark.usefixtures("browser_violations")

WORKSPACE_ID = UUID("11111111-1111-1111-1111-111111111111")
MEMBER_ID = UUID("44444444-4444-4444-4444-444444444444")
SESSION_COOKIE = "cry509-e2e-session"
CSRF_TOKEN = "csrf-cry509-e2e"


@dataclass
class _RecordingSender:
    sent: list[dict[str, str]] = field(default_factory=list)

    async def send_email(self, *, to_email: str, subject: str, body_text: str) -> None:
        self.sent.append({"to": to_email, "subject": subject, "body": body_text})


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
        return AuthIdentity(email="leecris241@gmail.com", principal=principal)

    async def issue_csrf_token(self, cookie_value: str | None) -> str:
        await self.authenticate(cookie_value)
        return CSRF_TOKEN

    async def verify_csrf(self, cookie_value: str | None, csrf_token: str | None) -> None:
        await self.authenticate(cookie_value)
        if csrf_token != CSRF_TOKEN:
            raise AuthenticationFailure(403, "Mã CSRF không hợp lệ")


@dataclass
class _StubMemberWebService:
    async def list_workspace_directory(
        self, workspace_id: UUID
    ) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        del workspace_id
        members = [
            {
                "membership_id": str(MEMBER_ID),
                "email": "operator@crypidian.io",
                "status": "ACTIVE",
                "roles": ["operator"],
                "primary_role": "operator",
                "mfa_enabled": True,
                "active_sessions": 1,
                "created_at_text": "03/12 10:00",
            }
        ]
        return members, []

    async def create_invitation(
        self,
        principal: Principal,
        *,
        email: str,
        role: Role,
        expires_hours: int,
        reason: str,
    ) -> str:
        del principal, email, role, expires_hours, reason
        return "e2e-invite-509"


@dataclass
class _StubPasswordResetService:
    async def issue_reset_token(
        self,
        principal: Principal,
        *,
        target_membership_id: UUID,
        current_password: str,
        reason: str,
    ) -> dict[str, object]:
        del target_membership_id, current_password, reason
        reset_path = f"/admin/reset-password?workspace={principal.workspace_id}&token=e2e-reset-509"
        return {
            "reset_token": "e2e-reset-509",
            "expires_at": "2026-12-03T18:00:00+00:00",
            "reset_path": reset_path,
            "target_email": "operator@crypidian.io",
        }


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _start_server() -> tuple[str, uvicorn.Server, threading.Thread, _RecordingSender]:
    app = FastAPI()
    sender = _RecordingSender()
    app.state.auth_service = _StubAuthService()
    app.state.member_admin_web_service = _StubMemberWebService()
    app.state.password_reset_service = _StubPasswordResetService()
    app.state.auth_email_service = AuthEmailService(
        sender=sender,
        public_base_url="https://admin.crypidian.local",
    )
    app.state.login_limiter = SharedAuthRateLimiter()
    app.state.settings = AppSettings(app_env="local", auth_test_totp_enabled=False, _env_file=None)
    app.state.templates = Jinja2Templates(directory="src/trading_bot/templates")
    app.mount("/static", StaticFiles(directory="src/trading_bot/static"), name="static")
    install_security_headers(app)
    app.include_router(members_web_router)

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    return f"http://127.0.0.1:{port}", server, thread, sender


def test_members_email_delivery_playwright() -> None:
    """Owner tạo lời mời và cấp mã reset -> UI hiển thị xác nhận đã gửi email & link fallback."""
    base_url, server, thread, sender = _start_server()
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

            page.goto(f"{base_url}/admin/members", wait_until="networkidle")
            overflow = page.evaluate(
                "() => document.documentElement.scrollWidth > window.innerWidth"
            )
            assert overflow is False

            page.get_by_label("Email người được mời").fill("newmember@crypidian.io")
            page.get_by_label("Lý do mời").fill("Bổ sung nhân sự vận hành")
            page.get_by_role("button", name="Tạo lời mời").click()
            expect(page.locator(".ops-alert--success")).to_contain_text(
                "Đã gửi email lời mời tới newmember@crypidian.io"
            )
            assert len(sender.sent) == 1

            page.get_by_text("Cấp mã đặt lại mật khẩu", exact=True).click()
            page.locator("input[name='current_password']").last.fill("OwnerStrong#2026")
            page.get_by_label("Lý do cấp mã đặt lại").fill("Thành viên quên mật khẩu")
            page.get_by_role("button", name="Tạo mã đặt lại 1 lần").click()
            expect(page.locator(".ops-alert--success")).to_contain_text(
                "Đã gửi email đặt lại mật khẩu tới operator@crypidian.io"
            )
            assert len(sender.sent) == 2

            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
