"""Playwright E2E cho CRY-507: Owner cấp token đặt lại mật khẩu và thành viên đặt lại thành công."""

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
from trading_bot.admin.web_router import router as admin_web_router
from trading_bot.auth.cookies import SESSION_COOKIE_BASE_NAME
from trading_bot.auth.password_reset import PasswordResetError
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity
from trading_bot.auth.shared_limiter import SharedAuthRateLimiter
from trading_bot.config.settings import AppSettings

pytestmark = pytest.mark.usefixtures("browser_violations")

WORKSPACE_ID = UUID("11111111-1111-1111-1111-111111111111")
MEMBER_ID = UUID("44444444-4444-4444-4444-444444444444")
SESSION_COOKIE = "cry507-e2e-session"
CSRF_TOKEN = "csrf-cry507-e2e"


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


@dataclass
class _StubPasswordResetService:
    issued_tokens: set[str] = field(default_factory=set)
    used_tokens: set[str] = field(default_factory=set)

    async def issue_reset_token(
        self,
        principal: Principal,
        *,
        target_membership_id: UUID,
        current_password: str,
        reason: str,
        ttl_minutes: int = 20,
    ) -> dict[str, object]:
        del target_membership_id, reason, ttl_minutes
        if current_password != "OwnerStrong#2026":
            raise PasswordResetError(403, "INVALID_OWNER_PASSWORD", "Mật khẩu Owner không đúng.")
        token = "e2e-reset-token-77"
        self.issued_tokens.add(token)
        return {
            "reset_token": token,
            "expires_at": datetime.now(UTC).isoformat(),
            "reset_path": f"/admin/reset-password?workspace={principal.workspace_id}&token={token}",
        }

    async def consume_reset_token(
        self,
        *,
        workspace_id: UUID,
        reset_token: str,
        new_password: str,
        totp_code: str | None = None,
    ) -> dict[str, object]:
        del workspace_id, new_password, totp_code
        if reset_token in self.used_tokens:
            raise PasswordResetError(401, "TOKEN_USED", "Token đặt lại mật khẩu đã được sử dụng.")
        if reset_token not in self.issued_tokens:
            raise PasswordResetError(401, "TOKEN_INVALID", "Token đặt lại mật khẩu không hợp lệ.")
        self.used_tokens.add(reset_token)
        return {"reset": True, "revoked_sessions": 1}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _start_server() -> tuple[str, uvicorn.Server, threading.Thread]:
    app = FastAPI()
    app.state.auth_service = _StubAuthService()
    app.state.member_admin_web_service = _StubMemberWebService()
    app.state.password_reset_service = _StubPasswordResetService()
    app.state.login_limiter = SharedAuthRateLimiter()
    app.state.settings = AppSettings(app_env="local", auth_test_totp_enabled=False, _env_file=None)
    app.state.templates = Jinja2Templates(directory="src/trading_bot/templates")
    app.mount("/static", StaticFiles(directory="src/trading_bot/static"), name="static")
    install_security_headers(app)
    app.include_router(admin_web_router)
    app.include_router(members_web_router)

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    return f"http://127.0.0.1:{port}", server, thread


def test_owner_issues_reset_token_and_member_resets_password_playwright() -> None:
    """Owner cấp token reset -> thành viên đặt lại mật khẩu -> chặn tái sử dụng."""
    base_url, server, thread = _start_server()
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            owner_ctx = browser.new_context(viewport={"width": 360, "height": 720})
            owner_ctx.add_cookies(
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
            owner_page = owner_ctx.new_page()
            watch_browser_violations(owner_page)

            owner_page.goto(f"{base_url}/admin/members", wait_until="networkidle")
            owner_page.get_by_text("Cấp mã đặt lại mật khẩu", exact=True).click()
            owner_page.locator("input[name='current_password']").last.fill("OwnerStrong#2026")
            owner_page.get_by_label("Lý do cấp mã đặt lại").fill("Thành viên quên mật khẩu")
            owner_page.get_by_role("button", name="Tạo mã đặt lại 1 lần").click()

            reset_url = owner_page.locator("#created-reset-url").inner_text().strip()
            assert "e2e-reset-token-77" in reset_url

            # Thành viên mở liên kết trên trình duyệt mới ở viewport mobile 360x720.
            member_ctx = browser.new_context(viewport={"width": 360, "height": 720})
            member_page = member_ctx.new_page()
            watch_browser_violations(member_page)
            member_page.goto(f"{base_url}{reset_url}", wait_until="networkidle")
            expect(
                member_page.get_by_role("heading", name="Nhập mã đặt lại & mật khẩu mới")
            ).to_be_visible()
            overflow = member_page.evaluate(
                "() => document.documentElement.scrollWidth > window.innerWidth"
            )
            assert overflow is False

            member_page.get_by_label("Mật khẩu mới (tối thiểu 14 ký tự)").fill("MemberNewPass#2026")
            member_page.get_by_label("Xác nhận mật khẩu mới").fill("MemberNewPass#2026")
            member_page.get_by_role("button", name="Xác nhận đặt lại mật khẩu").click()
            expect(member_page).to_have_url(f"{base_url}/admin/login?password_reset=1")

            # Thử dùng lại cùng một token -> bị từ chối.
            member_page.goto(f"{base_url}{reset_url}", wait_until="networkidle")
            member_page.get_by_label("Mật khẩu mới (tối thiểu 14 ký tự)").fill(
                "MemberReusePass#2026"
            )
            member_page.get_by_label("Xác nhận mật khẩu mới").fill("MemberReusePass#2026")
            member_page.get_by_role("button", name="Xác nhận đặt lại mật khẩu").click()
            expect(member_page.get_by_role("alert")).to_contain_text("đã được sử dụng")

            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
