"""Playwright E2E cho CRY-502: nút Đăng xuất & link Tài khoản trên topbar Admin Web."""

from __future__ import annotations

import socket
import threading
import time
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID, uuid4

import pytest
import uvicorn
from fastapi import Depends, FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from playwright.sync_api import expect, sync_playwright

from tests.e2e.csp_harness import (
    browser_violations,  # noqa: F401 - fixture nạp qua usefixtures
    install_security_headers,
    watch_browser_violations,
)
from trading_bot.admin.web_router import issue_admin_csrf_token
from trading_bot.admin.web_router import router as admin_web_router
from trading_bot.auth.cookies import SESSION_COOKIE_BASE_NAME
from trading_bot.auth.policy import MfaMethod, Permission, Principal, Role
from trading_bot.auth.route_policy import permission_route
from trading_bot.auth.router import current_identity
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity
from trading_bot.config.settings import AppSettings

pytestmark = pytest.mark.usefixtures("browser_violations")

SESSION_COOKIE = "cry502-playwright-session"
CSRF_TOKEN = "csrf-cry502-e2e"


class _StubAuthService:
    def __init__(self) -> None:
        self.revoked = False
        self.identity = AuthIdentity(
            principal=Principal(
                user_id=UUID(int=1),
                membership_id=UUID(int=2),
                workspace_id=UUID(int=3),
                roles=frozenset({Role.OPERATOR}),
                mfa_verified_at=datetime.now(UTC),
                mfa_method=MfaMethod.TOTP,
                session_id=uuid4(),
            ),
            email="operator@crypidian.io",
        )

    async def authenticate(self, cookie_value: str | None) -> AuthIdentity:
        if self.revoked or cookie_value != SESSION_COOKIE:
            raise AuthenticationFailure(401, "Phiên đăng nhập đã kết thúc")
        return self.identity

    async def issue_csrf_token(self, cookie_value: str | None) -> str:
        await self.authenticate(cookie_value)
        return CSRF_TOKEN

    async def verify_csrf(self, cookie_value: str | None, csrf_token: str | None) -> None:
        await self.authenticate(cookie_value)
        if csrf_token != CSRF_TOKEN:
            raise AuthenticationFailure(403, "Mã CSRF không hợp lệ")

    async def logout(self, cookie_value: str | None) -> None:
        if cookie_value == SESSION_COOKIE:
            self.revoked = True


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _build_app() -> tuple[FastAPI, _StubAuthService]:
    app = FastAPI()
    auth_service = _StubAuthService()
    app.state.auth_service = auth_service
    app.state.settings = AppSettings(app_env="local", _env_file=None)
    app.state.templates = Jinja2Templates(directory="src/trading_bot/templates")
    app.mount("/static", StaticFiles(directory="src/trading_bot/static"), name="static")
    install_security_headers(app)
    app.include_router(admin_web_router)

    @app.get(
        "/admin/cry502-shell",
        dependencies=[permission_route(Permission.WORKSPACE_READ)],
    )
    async def cry502_shell(
        request: Request,
        identity: Annotated[AuthIdentity, Depends(current_identity)],
    ) -> Any:
        return app.state.templates.TemplateResponse(
            request=request,
            name="admin/error.html",
            context={
                "identity": identity,
                "csrf_token": await issue_admin_csrf_token(request),
                "error_status": 200,
                "error_message": "Trang kiểm thử topbar",
            },
            headers={"Cache-Control": "no-store"},
        )

    return app, auth_service


def _start_server(app: FastAPI) -> tuple[str, uvicorn.Server, threading.Thread]:
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    return f"http://127.0.0.1:{port}", server, thread


def test_admin_topbar_logout_and_account_link_playwright() -> None:
    """Kiểm tra topbar có link /admin/account, nút Đăng xuất >= 44px ở mobile và logout."""
    app, auth_service = _build_app()
    base_url, server, thread = _start_server(app)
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

            page.goto(f"{base_url}/admin/cry502-shell", wait_until="networkidle")
            account_link = page.locator("a.user-account-link")
            expect(account_link).to_be_visible()
            expect(account_link).to_have_attribute("href", "/admin/account")

            logout_btn = page.get_by_role("button", name="Đăng xuất")
            expect(logout_btn).to_be_visible()
            box = logout_btn.bounding_box()
            assert box is not None
            assert box["height"] >= 44.0
            assert box["width"] >= 44.0
            overflow = page.evaluate(
                "() => document.documentElement.scrollWidth > window.innerWidth"
            )
            assert overflow is False

            with page.expect_response(
                lambda resp: resp.request.method == "POST" and resp.url.endswith("/admin/logout")
            ) as logout_resp_info:
                logout_btn.click()
            assert logout_resp_info.value.status == 303
            expect(page).to_have_url(f"{base_url}/admin/login")
            assert auth_service.revoked is True

            # Sau khi đăng xuất, truy cập lại route bảo vệ phải bị từ chối 401 (phiên đã thu hồi).
            revisit = page.goto(f"{base_url}/admin/cry502-shell", wait_until="networkidle")
            assert revisit is not None
            assert revisit.status == 401

            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
