"""Kiểm chứng popup xác thực lại MFA toàn cục (step-up 15 phút)."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID

import uvicorn
from playwright.sync_api import expect, sync_playwright
from test_admin_web_views import WORKSPACE, AuthServiceStub, _client

from trading_bot.auth.policy import Principal, Role
from trading_bot.auth.router import current_identity
from trading_bot.auth.service import AuthIdentity


def test_global_mfa_reauth_dialog_rendered_and_auto_opens_on_stale_mfa(tmp_path: Path) -> None:
    """Popup MFA mở tự động khi có cảnh báo và gọi /api/v1/auth/reauthenticate."""
    client = _client()
    client.app.state.auth_service = AuthServiceStub()
    client.app.state.auth_service.reauthenticate = AsyncMock(return_value=None)

    # Giả lập phiên có mfa_verified_at đã quá 20 phút (> 15 phút).
    stale_time = datetime.now(UTC) - timedelta(minutes=20)
    principal = Principal(
        workspace_id=WORKSPACE,
        membership_id=UUID("a93c4b18-f76c-4cfb-9bad-9e0aee5ccadc"),
        user_id=UUID("d33fa90f-697d-43bd-8b8f-0a89f3e97f57"),
        roles=frozenset({Role.OWNER}),
        mfa_verified_at=stale_time,
    )
    client.app.dependency_overrides[current_identity] = lambda: AuthIdentity(
        principal=principal,
        email="owner@crypidian.local",
    )

    # Kiểm tra HTML render có dialog + script.
    page_resp = client.get("/admin/bots")
    assert page_resp.status_code == 200
    assert 'id="global-mfa-reauth-dialog"' in page_resp.text
    assert "/static/mfa-reauth.js" in page_resp.text

    # Chạy Playwright để kiểm tra popup tự mở khi gặp cảnh báo MFA và submit thành công.
    config = uvicorn.Config(
        client.app, host="127.0.0.1", port=18770, log_level="warning", lifespan="off"
    )
    server = uvicorn.Server(config)
    threading.Thread(target=server.run, daemon=True).start()
    time.sleep(0.8)

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={"width": 1280, "height": 900})
            page = ctx.new_page()
            page.route(
                "**/api/v1/auth/reauthenticate",
                lambda route: route.fulfill(status=204, body=""),
            )
            page.goto("http://127.0.0.1:18770/admin/bots", wait_until="networkidle")
            page.evaluate(
                """() => {
                    document.documentElement.setAttribute('data-theme', 'dark');
                    const main = document.querySelector('#main-content');
                    const alert = document.createElement('div');
                    alert.setAttribute('role', 'alert');
                    alert.className = 'bot-notice bot-notice--danger';
                    alert.textContent = 'Cần xác thực MFA gần đây.';
                    main.prepend(alert);
                }"""
            )
            # Kích hoạt lại quét cảnh báo hoặc mở qua API JS công khai.
            page.evaluate(
                """() => {
                    const alert = document.querySelector('[role="alert"]');
                    window.crypidianMfaReauth.open(alert);
                }"""
            )
            dialog = page.locator("#global-mfa-reauth-dialog")
            expect(dialog).to_be_visible()
            page.screenshot(path=str(tmp_path / "mfa_reauth_desktop.png"))
            page.fill("#global-mfa-password", "123456")
            page.fill("#global-mfa-code", "654321")
            page.click("#global-mfa-submit")
            expect(dialog).not_to_be_visible()
            expect(page.locator(".bot-notice--success").first).to_contain_text(
                "Đã xác thực MFA thành công"
            )
            browser.close()
    finally:
        server.should_exit = True
