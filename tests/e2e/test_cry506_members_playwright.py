"""Playwright E2E cho CRY-506: Owner mời thành viên, chấp nhận lời mời + QR 2FA & reset MFA."""

from __future__ import annotations

import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pyotp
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
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity
from trading_bot.config.settings import AppSettings

pytestmark = pytest.mark.usefixtures("browser_violations")

WORKSPACE_ID = UUID("11111111-1111-1111-1111-111111111111")
MEMBER_ID = UUID("44444444-4444-4444-4444-444444444444")
SESSION_COOKIE = "cry506-e2e-session"
CSRF_TOKEN = "csrf-cry506-e2e"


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
    accepted_invites: list[str] = field(default_factory=list)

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
        return "e2e-invite-token"

    async def accept_invitation(
        self,
        *,
        workspace_id: UUID,
        invite_token: str,
        password: str,
        totp_secret: str,
    ) -> None:
        del workspace_id, password, totp_secret
        self.accepted_invites.append(invite_token)


@dataclass
class _StubSecurityService:
    async def admin_reset_member_mfa(
        self,
        principal: Principal,
        *,
        target_membership_id: UUID,
        current_password: str,
        reason: str,
        identity_verified: bool,
        issue_one_time_recovery_code: bool,
    ) -> dict[str, object]:
        del principal, target_membership_id, current_password, reason
        del identity_verified, issue_one_time_recovery_code
        return {"reset": True, "one_time_recovery_code": "E2E-RESET-CODE-77"}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _start_server() -> tuple[str, uvicorn.Server, threading.Thread, _StubMemberWebService]:
    app = FastAPI()
    member_service = _StubMemberWebService()
    app.state.auth_service = _StubAuthService()
    app.state.member_admin_web_service = member_service
    app.state.account_security_service = _StubSecurityService()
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
    return f"http://127.0.0.1:{port}", server, thread, member_service


def test_owner_members_invite_accept_and_mfa_reset_playwright() -> None:
    """Owner mời thành viên -> chấp nhận lời mời cài QR 2FA -> Owner đặt lại MFA."""
    base_url, server, thread, member_service = _start_server()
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
            page = owner_ctx.new_page()
            watch_browser_violations(page)

            page.goto(f"{base_url}/admin/members", wait_until="networkidle")
            expect(
                page.get_by_role("heading", name="Quản trị Thành viên & Lời mời")
            ).to_be_visible()
            overflow = page.evaluate(
                "() => document.documentElement.scrollWidth > window.innerWidth"
            )
            assert overflow is False

            # Owner tạo lời mời.
            page.get_by_label("Email người được mời").fill("newmember@crypidian.io")
            page.get_by_label("Lý do mời").fill("Bổ sung nhân sự vận hành")
            page.get_by_role("button", name="Tạo lời mời").click()
            invite_url = page.locator("#created-invite-url").inner_text().strip()
            assert "e2e-invite-token" in invite_url

            # Owner reset MFA thành viên.
            page.get_by_text("Đặt lại MFA", exact=True).click()
            page.locator('form[action$="/mfa-reset"]').get_by_label("Mật khẩu Owner").fill(
                "OwnerStrong#2026"
            )
            page.get_by_label("Lý do đặt lại MFA").fill("Thành viên mất điện thoại")
            page.get_by_label("Đã xác minh danh tính thành viên").check()
            page.get_by_role("button", name="Xác nhận đặt lại MFA").click()
            expect(page.locator("#member-reset-recovery-code")).to_have_text("E2E-RESET-CODE-77")

            # Thành viên mở link mời ở trình duyệt mới, đặt mật khẩu + quét/xác nhận QR TOTP.
            invitee_ctx = browser.new_context(viewport={"width": 360, "height": 720})
            invitee_page = invitee_ctx.new_page()
            watch_browser_violations(invitee_page)
            invitee_page.goto(f"{base_url}{invite_url}", wait_until="networkidle")
            expect(invitee_page.locator("svg.account-qr-svg")).to_be_visible()
            secret = invitee_page.locator("#invite-totp-secret").inner_text().strip()
            otp = pyotp.TOTP(secret).now()
            invitee_page.get_by_label("Mật khẩu mới (tối thiểu 14 ký tự)").fill(
                "InviteeStrongPass#2026"
            )
            invitee_page.get_by_label("Xác nhận mật khẩu").fill("InviteeStrongPass#2026")
            invitee_page.get_by_label("Mã xác thực 6 chữ số").fill(otp)
            invitee_page.get_by_role("button", name="Hoàn tất kích hoạt").click()
            expect(invitee_page).to_have_url(f"{base_url}/admin/login?invited=1")
            assert member_service.accepted_invites == ["e2e-invite-token"]

            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
