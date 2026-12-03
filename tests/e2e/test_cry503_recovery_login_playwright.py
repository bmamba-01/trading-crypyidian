"""Playwright E2E cho CRY-503: luồng đăng nhập bằng mã khôi phục một lần."""

from __future__ import annotations

import socket
import threading
import time
from datetime import UTC, datetime
from uuid import uuid4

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
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.security import SharedAuthRateLimiter
from trading_bot.auth.service import AuthenticationFailure, LoginResult
from trading_bot.config.settings import AppSettings

pytestmark = pytest.mark.usefixtures("browser_violations")


class _StubSecurityService:
    def __init__(self) -> None:
        self.used_codes: set[str] = set()

    async def recovery_login(
        self,
        *,
        workspace_slug: str,
        email: str,
        password: str,
        recovery_code: str,
    ) -> LoginResult:
        normalized = recovery_code.strip().upper()
        if (
            workspace_slug != "crypidian-local"
            or email != "operator@crypidian.io"
            or password != "a-strong-password-14"
            or normalized != "RECOVER-1234"
            or normalized in self.used_codes
        ):
            raise AuthenticationFailure(401, "Mã khôi phục không hợp lệ")
        self.used_codes.add(normalized)
        wid = uuid4()
        principal = Principal(
            workspace_id=wid,
            user_id=uuid4(),
            membership_id=uuid4(),
            roles=frozenset({Role.OPERATOR}),
            session_id=uuid4(),
            mfa_verified_at=datetime.now(UTC),
            mfa_method=MfaMethod.TOTP,
        )
        return LoginResult(
            email=email,
            principal=principal,
            cookie_value=f"{wid}:recovery-cookie-ok",
            csrf_token="csrf-recovery-e2e",
        )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _start_server() -> tuple[str, uvicorn.Server, threading.Thread, _StubSecurityService]:
    app = FastAPI()
    security_service = _StubSecurityService()
    app.state.account_security_service = security_service
    app.state.login_limiter = SharedAuthRateLimiter()
    app.state.settings = AppSettings(app_env="local", _env_file=None)
    app.state.templates = Jinja2Templates(directory="src/trading_bot/templates")
    app.mount("/static", StaticFiles(directory="src/trading_bot/static"), name="static")
    install_security_headers(app)
    app.include_router(admin_web_router)

    @app.get("/admin/account")
    async def account_stub() -> dict[str, str]:
        return {"page": "account"}

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    return f"http://127.0.0.1:{port}", server, thread, security_service


def test_recovery_login_browser_workflow_playwright() -> None:
    """Từ /admin/login đi qua /admin/recovery-login, dùng mã 1 lần thành công và lần 2 bị 401."""
    base_url, server, thread, service = _start_server()
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            context = browser.new_context(viewport={"width": 360, "height": 720})
            page = context.new_page()
            watch_browser_violations(page)

            page.goto(f"{base_url}/admin/login", wait_until="networkidle")
            rec_link = page.get_by_role(
                "link", name="Mất ứng dụng xác thực? Đăng nhập bằng mã khôi phục"
            )
            expect(rec_link).to_be_visible()
            link_box = rec_link.bounding_box()
            assert link_box is not None
            assert link_box["height"] >= 44.0
            rec_link.click()

            expect(page).to_have_url(f"{base_url}/admin/recovery-login")
            overflow = page.evaluate(
                "() => document.documentElement.scrollWidth > window.innerWidth"
            )
            assert overflow is False

            page.get_by_label("Mã không gian làm việc").fill("crypidian-local")
            page.get_by_label("Địa chỉ thư điện tử").fill("operator@crypidian.io")
            page.get_by_label("Mật khẩu").fill("a-strong-password-14")
            page.get_by_label("Mã khôi phục một lần").fill("RECOVER-1234")
            with page.expect_response(
                lambda resp: (
                    resp.request.method == "POST" and resp.url.endswith("/admin/recovery-login")
                )
            ) as rec_resp_info:
                page.get_by_role("button", name="Đăng nhập bằng mã khôi phục").click()
            assert rec_resp_info.value.status == 303
            expect(page).to_have_url(f"{base_url}/admin/account?recovery_notice=1")
            cookies = {c["name"]: c["value"] for c in context.cookies()}
            assert SESSION_COOKIE_BASE_NAME in cookies
            assert "RECOVER-1234" in service.used_codes

            # Tái sử dụng mã khôi phục lần 2 phải bị từ chối 401 kèm thông báo lỗi.
            page.goto(f"{base_url}/admin/recovery-login", wait_until="networkidle")
            page.get_by_label("Mã không gian làm việc").fill("crypidian-local")
            page.get_by_label("Địa chỉ thư điện tử").fill("operator@crypidian.io")
            page.get_by_label("Mật khẩu").fill("a-strong-password-14")
            page.get_by_label("Mã khôi phục một lần").fill("RECOVER-1234")
            with page.expect_response(
                lambda resp: (
                    resp.request.method == "POST" and resp.url.endswith("/admin/recovery-login")
                )
            ) as reuse_resp_info:
                page.get_by_role("button", name="Đăng nhập bằng mã khôi phục").click()
            assert reuse_resp_info.value.status == 401
            expect(page.get_by_role("alert")).to_be_visible()

            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
