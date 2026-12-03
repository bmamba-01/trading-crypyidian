"""Playwright E2E cho CRY-504: trang /admin/account, đổi mật khẩu và thu hồi phiên."""

from __future__ import annotations

import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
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
from trading_bot.admin.web_router import router as admin_web_router
from trading_bot.auth.cookies import SESSION_COOKIE_BASE_NAME
from trading_bot.auth.mfa_recovery import AccountSecurityError
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity
from trading_bot.config.settings import AppSettings

pytestmark = pytest.mark.usefixtures("browser_violations")

SESSION_COOKIE = "cry504-e2e-session"
CSRF_TOKEN = "csrf-cry504-e2e"


@dataclass
class _StubSessionSummary:
    id: UUID
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime
    idle_expires_at: datetime
    mfa_verified_at: datetime | None
    mfa_method: str | None
    is_current: bool


@dataclass
class _StubAuthService:
    current_session_id: UUID = field(default_factory=uuid4)
    other_session_id: UUID = field(default_factory=uuid4)
    revoked_ids: list[UUID] = field(default_factory=list)

    async def authenticate(self, cookie_value: str | None) -> AuthIdentity:
        if cookie_value != SESSION_COOKIE or self.current_session_id in self.revoked_ids:
            raise AuthenticationFailure(401, "Phiên không hợp lệ")
        principal = Principal(
            workspace_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id=UUID("22222222-2222-2222-2222-222222222222"),
            membership_id=UUID("33333333-3333-3333-3333-333333333333"),
            roles=frozenset({Role.RISK_ADMIN}),
            session_id=self.current_session_id,
            mfa_verified_at=datetime.now(UTC),
            mfa_method=MfaMethod.TOTP,
        )
        return AuthIdentity(email="risk@crypidian.io", principal=principal)

    async def issue_csrf_token(self, cookie_value: str | None) -> str:
        await self.authenticate(cookie_value)
        return CSRF_TOKEN

    async def verify_csrf(self, cookie_value: str | None, csrf_token: str | None) -> None:
        await self.authenticate(cookie_value)
        if csrf_token != CSRF_TOKEN:
            raise AuthenticationFailure(403, "Mã CSRF không hợp lệ")

    async def list_active_sessions(self, principal: Principal) -> list[_StubSessionSummary]:
        now = datetime.now(UTC)
        rows = [
            _StubSessionSummary(
                id=principal.session_id,
                created_at=now - timedelta(hours=1),
                last_seen_at=now,
                expires_at=now + timedelta(hours=11),
                idle_expires_at=now + timedelta(minutes=30),
                mfa_verified_at=now,
                mfa_method="TOTP",
                is_current=True,
            ),
            _StubSessionSummary(
                id=self.other_session_id,
                created_at=now - timedelta(hours=2),
                last_seen_at=now - timedelta(minutes=10),
                expires_at=now + timedelta(hours=10),
                idle_expires_at=now + timedelta(minutes=20),
                mfa_verified_at=now - timedelta(hours=2),
                mfa_method="TOTP",
                is_current=False,
            ),
        ]
        return [r for r in rows if r.id not in self.revoked_ids]

    async def revoke_session(
        self, principal: Principal, *, session_id: UUID, reason: str | None = None
    ) -> SimpleNamespace:
        del reason
        self.revoked_ids.append(session_id)
        return SimpleNamespace(
            session_id=session_id,
            membership_id=principal.membership_id,
            revoked_at=datetime.now(UTC),
        )


@dataclass
class _StubSecurityService:
    auth_service: _StubAuthService
    current_password: str = "OldStrongPass#2026"

    async def recovery_code_status(self, principal: Principal) -> dict[str, int]:
        del principal
        return {"remaining_codes": 8, "used_codes": 0}

    async def change_password(
        self, principal: Principal, *, current_password: str, new_password: str
    ) -> dict[str, object]:
        del principal
        if current_password != self.current_password:
            raise AccountSecurityError(401, "INVALID_PASSWORD", "Mật khẩu hiện tại không đúng.")
        if len(new_password) < 14:
            raise AccountSecurityError(422, "WEAK_PASSWORD", "Mật khẩu cần tối thiểu 14 ký tự.")
        self.current_password = new_password
        return {"changed": True}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _start_server() -> tuple[
    str, uvicorn.Server, threading.Thread, _StubAuthService, _StubSecurityService
]:
    app = FastAPI()
    auth_service = _StubAuthService()
    sec_service = _StubSecurityService(auth_service=auth_service)
    app.state.auth_service = auth_service
    app.state.account_security_service = sec_service
    app.state.settings = AppSettings(app_env="local", _env_file=None)
    app.state.templates = Jinja2Templates(directory="src/trading_bot/templates")
    app.mount("/static", StaticFiles(directory="src/trading_bot/static"), name="static")
    install_security_headers(app)
    app.include_router(admin_web_router)

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    return f"http://127.0.0.1:{port}", server, thread, auth_service, sec_service


def test_account_page_change_password_and_revoke_session_playwright() -> None:
    """Trên /admin/account: đổi mật khẩu, thu hồi phiên khác và kiểm tra mobile 360px."""
    base_url, server, thread, auth_service, sec_service = _start_server()
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            context = browser.new_context(viewport={"width": 360, "height": 720})
            context.add_cookies(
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
            page = context.new_page()
            watch_browser_violations(page)

            page.goto(f"{base_url}/admin/account", wait_until="networkidle")
            expect(page.get_by_role("heading", name="Tài khoản & Bảo mật")).to_be_visible()
            overflow = page.evaluate(
                "() => document.documentElement.scrollWidth > window.innerWidth"
            )
            assert overflow is False

            # Thu hồi phiên khác.
            revoke_btn = page.get_by_role("button", name="Thu hồi")
            expect(revoke_btn).to_be_visible()
            revoke_box = revoke_btn.bounding_box()
            assert revoke_box is not None
            assert revoke_box["height"] >= 44.0
            revoke_btn.click()
            expect(page).to_have_url(f"{base_url}/admin/account?session_revoked=1")
            assert auth_service.other_session_id in auth_service.revoked_ids

            # Đổi mật khẩu trên mobile.
            page.get_by_label("Mật khẩu hiện tại").fill("OldStrongPass#2026")
            page.get_by_label("Mật khẩu mới (tối thiểu 14 ký tự)").fill("NewStrongPass#2026!")
            page.get_by_label("Xác nhận mật khẩu mới").fill("NewStrongPass#2026!")
            submit_btn = page.get_by_role("button", name="Cập nhật mật khẩu")
            submit_box = submit_btn.bounding_box()
            assert submit_box is not None
            assert submit_box["height"] >= 44.0
            submit_btn.click()
            expect(page).to_have_url(f"{base_url}/admin/account?password_changed=1")
            assert sec_service.current_password == "NewStrongPass#2026!"

            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
