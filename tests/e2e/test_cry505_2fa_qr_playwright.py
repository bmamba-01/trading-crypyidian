"""Playwright E2E cho CRY-505: xoay TOTP Authenticator (QR SVG nội bộ) & Recovery Codes."""

from __future__ import annotations

import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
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
from trading_bot.admin.web_router import router as admin_web_router
from trading_bot.auth.cookies import SESSION_COOKIE_BASE_NAME
from trading_bot.auth.mfa_recovery import AccountSecurityError
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity
from trading_bot.config.settings import AppSettings

pytestmark = pytest.mark.usefixtures("browser_violations")

SESSION_COOKIE = "cry505-e2e-session"
CSRF_TOKEN = "csrf-cry505-e2e"


@dataclass
class _StubAuthService:
    async def authenticate(self, cookie_value: str | None) -> AuthIdentity:
        if cookie_value != SESSION_COOKIE:
            raise AuthenticationFailure(401, "Phiên không hợp lệ")
        principal = Principal(
            workspace_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id=UUID("22222222-2222-2222-2222-222222222222"),
            membership_id=UUID("33333333-3333-3333-3333-333333333333"),
            roles=frozenset({Role.STRATEGY_ADMIN}),
            session_id=uuid4(),
            mfa_verified_at=datetime.now(UTC),
            mfa_method=MfaMethod.TOTP,
        )
        return AuthIdentity(email="strategy@crypidian.io", principal=principal)

    async def issue_csrf_token(self, cookie_value: str | None) -> str:
        await self.authenticate(cookie_value)
        return CSRF_TOKEN

    async def verify_csrf(self, cookie_value: str | None, csrf_token: str | None) -> None:
        await self.authenticate(cookie_value)
        if csrf_token != CSRF_TOKEN:
            raise AuthenticationFailure(403, "Mã CSRF không hợp lệ")

    async def list_active_sessions(self, principal: Principal) -> list[object]:
        del principal
        return []


@dataclass
class _StubSecurityService:
    pending_factor_id: UUID = field(default_factory=uuid4)
    pending_secret: str = field(default_factory=pyotp.random_base32)
    activated: bool = False
    recovery_code_generation_calls: int = 0

    async def recovery_code_status(self, principal: Principal) -> dict[str, int]:
        del principal
        return {"remaining_codes": 8, "used_codes": 0}

    async def initiate_totp_rotation(
        self,
        principal: Principal,
        *,
        current_password: str,
        current_code: str | None = None,
    ) -> dict[str, object]:
        del principal, current_code
        if current_password != "StrongPass#2026":
            raise AccountSecurityError(401, "INVALID_PASSWORD", "Mật khẩu hiện tại không đúng.")
        uri = pyotp.TOTP(self.pending_secret).provisioning_uri(
            name="strategy@crypidian.io", issuer_name="Crypidian"
        )
        return {
            "factor_id": str(self.pending_factor_id),
            "mfa_setup_uri": uri,
            "status": "pending_verification",
        }

    async def confirm_totp_rotation(
        self, principal: Principal, *, factor_id: UUID, code: str
    ) -> dict[str, object]:
        del principal
        if factor_id != self.pending_factor_id or not pyotp.TOTP(self.pending_secret).verify(code):
            raise AccountSecurityError(401, "INVALID_TOTP_CODE", "Mã OTP không hợp lệ.")
        self.activated = True
        return {"activated": True}

    async def regenerate_recovery_codes(
        self, principal: Principal, *, current_password: str
    ) -> dict[str, object]:
        del principal
        if current_password != "StrongPass#2026":
            raise AccountSecurityError(401, "INVALID_PASSWORD", "Mật khẩu hiện tại không đúng.")
        self.recovery_code_generation_calls += 1
        return {"recovery_codes": [f"REC-000{i}-AB" for i in range(1, 9)], "count": 8}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _start_server() -> tuple[str, uvicorn.Server, threading.Thread, _StubSecurityService]:
    app = FastAPI()
    auth_service = _StubAuthService()
    sec_service = _StubSecurityService()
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
    return f"http://127.0.0.1:{port}", server, thread, sec_service


def test_account_2fa_qr_svg_and_recovery_codes_playwright(tmp_path: Path) -> None:
    """Kiểm tra luồng xoay TOTP (QR SVG nội bộ + xác nhận pyotp) và tạo lại recovery codes."""
    base_url, server, thread, sec_service = _start_server()
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            context = browser.new_context(viewport={"width": 360, "height": 720})
            context.grant_permissions(["clipboard-read", "clipboard-write"])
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
            page.get_by_label("Mật khẩu hiện tại (để tạo mã 2FA mới)").fill("StrongPass#2026")
            page.get_by_role("button", name="Tạo mã 2FA / QR mới").click()

            qr_svg = page.locator("svg.account-qr-svg")
            expect(qr_svg).to_be_visible()
            secret_text = page.locator("#totp-secret-value").inner_text().strip()
            assert secret_text == sec_service.pending_secret
            overflow = page.evaluate(
                "() => document.documentElement.scrollWidth > window.innerWidth"
            )
            assert overflow is False

            otp = pyotp.TOTP(secret_text).now()
            page.get_by_label("Mã 6 chữ số từ ứng dụng xác thực mới").fill(otp)
            page.get_by_role("button", name="Xác nhận kích hoạt 2FA").click()
            expect(page).to_have_url(f"{base_url}/admin/account?totp_rotated=1")
            assert sec_service.activated is True

            page.get_by_label("Mật khẩu hiện tại (để tạo lại bộ mã khôi phục)").fill(
                "StrongPass#2026"
            )
            recovery_post_requests: list[str] = []

            def record_recovery_request(request: object) -> None:
                if getattr(request, "method", None) == "POST" and str(
                    getattr(request, "url", "")
                ).endswith("/admin/account/recovery-codes/regenerate"):
                    recovery_post_requests.append(str(request.url))

            page.on("request", record_recovery_request)
            page.get_by_role("button", name="Tạo lại bộ mã khôi phục").click()
            expect(page).to_have_url(f"{base_url}/admin/account?totp_rotated=1")
            expect(page.locator("#recovery-codes-list")).to_be_visible()
            assert "REC-0001-AB" in page.locator("#recovery-codes-list").inner_text()
            recovery_codes = page.locator("#recovery-codes-list li").all_text_contents()
            assert sec_service.recovery_code_generation_calls == 1
            assert len(recovery_post_requests) == 1
            copy_btn = page.get_by_role("button", name="Sao chép tất cả")
            copy_box = copy_btn.bounding_box()
            assert copy_box is not None
            assert copy_box["height"] >= 44.0
            copy_btn.click()
            expect(page.get_by_role("button", name="Đã sao chép")).to_be_visible()
            assert page.evaluate("() => navigator.clipboard.readText()").splitlines() == [
                code.strip() for code in recovery_codes
            ]

            with page.expect_download() as download_info:
                page.get_by_role("button", name="Tải file .txt").click()
            download_path = tmp_path / "recovery-codes.txt"
            download_info.value.save_as(download_path)
            assert download_path.read_text(encoding="utf-8").splitlines() == [
                code.strip() for code in recovery_codes
            ]

            page.reload(wait_until="networkidle")
            expect(page.locator("#recovery-codes-list")).to_have_count(0)
            assert sec_service.recovery_code_generation_calls == 1
            assert len(recovery_post_requests) == 1
            for code in recovery_codes:
                assert code not in page.locator("body").inner_text()

            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
