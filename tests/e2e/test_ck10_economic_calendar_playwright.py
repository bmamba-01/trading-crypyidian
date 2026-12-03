"""Playwright E2E cho trang Lịch sự kiện kinh tế (/admin/calendar)."""

from __future__ import annotations

import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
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
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.security import SharedAuthRateLimiter
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity
from trading_bot.config.settings import AppSettings

pytestmark = pytest.mark.usefixtures("browser_violations")

OWNER_COOKIE = "calendar-owner-session"
VIEWER_COOKIE = "calendar-viewer-session"
CSRF_TOKEN = "csrf-calendar-e2e"


@dataclass
class _StubAuthService:
    async def authenticate(self, cookie_value: str | None) -> AuthIdentity:
        if cookie_value == OWNER_COOKIE:
            role = Role.OWNER
            email = "owner@crypidian.io"
        elif cookie_value == VIEWER_COOKIE:
            role = Role.ANALYST_REVIEWER
            email = "viewer@crypidian.io"
        else:
            raise AuthenticationFailure(401, "Phiên không hợp lệ")
        principal = Principal(
            workspace_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id=UUID("22222222-2222-2222-2222-222222222222"),
            membership_id=UUID("33333333-3333-3333-3333-333333333333"),
            roles=frozenset({role}),
            session_id=uuid4(),
            mfa_verified_at=datetime.now(UTC),
            mfa_method=MfaMethod.TOTP,
        )
        return AuthIdentity(email=email, principal=principal)

    async def issue_csrf_token(self, cookie_value: str | None) -> str:
        await self.authenticate(cookie_value)
        return CSRF_TOKEN

    async def verify_csrf(self, cookie_value: str | None, csrf_token: str | None) -> None:
        await self.authenticate(cookie_value)
        if csrf_token != CSRF_TOKEN:
            raise AuthenticationFailure(403, "CSRF không hợp lệ")


@dataclass
class _StubCalendarService:
    events: list[dict[str, object]] = field(default_factory=list)

    async def list_between(
        self, principal: Principal, *, start: datetime, end: datetime
    ) -> list[dict[str, object]]:
        del principal, start, end
        return list(self.events)

    async def create(self, principal: Principal, data: object, *, reason: str) -> dict[str, object]:
        del principal, reason
        item = {
            "id": str(uuid4()),
            "title": data.title,
            "region": data.region,
            "impact": data.impact,
            "event_at": data.event_at.isoformat(),
            "note": getattr(data, "note", None),
        }
        self.events.append(item)
        return item

    async def update(
        self, principal: Principal, event_id: UUID, data: object, *, reason: str
    ) -> dict[str, object]:
        del principal, reason
        for item in self.events:
            if item["id"] == str(event_id):
                item["title"] = data.title
                item["region"] = data.region
                item["impact"] = data.impact
                item["event_at"] = data.event_at.isoformat()
                item["note"] = getattr(data, "note", None)
                return item
        raise AssertionError("Event không tồn tại")

    async def delete(self, principal: Principal, event_id: UUID, *, reason: str) -> None:
        del principal, reason
        self.events = [item for item in self.events if item["id"] != str(event_id)]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _run_server(app: FastAPI, port: int) -> tuple[uvicorn.Server, threading.Thread]:
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started
    return server, thread


def test_economic_calendar_crud_permissions_and_responsive_playwright() -> None:
    """Playwright E2E: phân quyền đọc/ghi, CRUD lịch kinh tế kèm banner và mobile 360px."""
    app = FastAPI()
    app.state.auth_service = _StubAuthService()
    app.state.economic_calendar_service = _StubCalendarService()
    app.state.login_limiter = SharedAuthRateLimiter()
    app.state.settings = AppSettings(app_env="local", session_idle_timeout_minutes=30)
    app.state.templates = Jinja2Templates(directory="src/trading_bot/templates")
    install_security_headers(app)
    app.mount("/static", StaticFiles(directory="src/trading_bot/static"), name="static")
    app.include_router(admin_web_router)

    port = _free_port()
    server, thread = _run_server(app, port)
    base_url = f"http://127.0.0.1:{port}"
    future_local = (datetime.now(UTC) + timedelta(days=2)).strftime("%Y-%m-%dT20:30")

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()

            # 1. Analyst Reviewer chỉ có quyền xem (không thấy form thêm/sửa/xóa).
            viewer_ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            viewer_ctx.add_cookies(
                [
                    {
                        "name": SESSION_COOKIE_BASE_NAME,
                        "value": VIEWER_COOKIE,
                        "url": base_url,
                        "httpOnly": True,
                        "sameSite": "Strict",
                    }
                ]
            )
            viewer_page = viewer_ctx.new_page()
            watch_browser_violations(viewer_page)
            viewer_page.goto(f"{base_url}/admin/calendar", wait_until="networkidle")
            expect(viewer_page.get_by_role("heading", name="Lịch sự kiện kinh tế")).to_be_visible()
            expect(viewer_page.get_by_role("button", name="Thêm sự kiện")).to_have_count(0)
            expect(viewer_page.locator("#main-content").get_by_role("status")).to_contain_text(
                "Chưa có sự kiện nào trong khoảng này."
            )
            viewer_ctx.close()

            # 2. Owner thêm, sửa, xóa sự kiện với banner thông báo và kiểm tra mobile 360px.
            owner_ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            owner_ctx.add_cookies(
                [
                    {
                        "name": SESSION_COOKIE_BASE_NAME,
                        "value": OWNER_COOKIE,
                        "url": base_url,
                        "httpOnly": True,
                        "sameSite": "Strict",
                    }
                ]
            )
            page = owner_ctx.new_page()
            watch_browser_violations(page)

            page.goto(f"{base_url}/admin/calendar", wait_until="networkidle")
            page.get_by_label("Tên sự kiện").fill("FOMC Rate Decision")
            page.get_by_label("Khu vực").fill("US")
            page.get_by_label("Mức tác động").select_option("HIGH")
            page.get_by_label("Thời điểm").fill(future_local)
            page.get_by_label("Ghi chú").fill("Biến động mạnh USD")
            page.get_by_label("Lý do thay đổi (ghi vào nhật ký kiểm toán)").fill(
                "Thêm lịch họp FOMC tháng 12"
            )
            page.get_by_role("button", name="Thêm sự kiện").click()

            expect(page).to_have_url(f"{base_url}/admin/calendar?notice=created")
            expect(
                page.locator("#main-content")
                .get_by_role("status")
                .filter(has_text="Đã thêm sự kiện mới vào lịch nội bộ.")
            ).to_be_visible()
            expect(page.get_by_text("FOMC Rate Decision", exact=True)).to_be_visible()

            # Sửa sự kiện.
            page.get_by_role("link", name="Sửa").click()
            expect(page.get_by_role("heading", name="Sửa sự kiện")).to_be_visible()
            page.get_by_label("Tên sự kiện").fill("FOMC & Powell Press")
            page.get_by_label("Lý do thay đổi (ghi vào nhật ký kiểm toán)").fill(
                "Bổ sung họp báo sau FOMC"
            )
            page.get_by_role("button", name="Lưu thay đổi").click()

            expect(page).to_have_url(f"{base_url}/admin/calendar?notice=updated")
            expect(
                page.locator("#main-content")
                .get_by_role("status")
                .filter(has_text="Đã cập nhật sự kiện kinh tế.")
            ).to_be_visible()
            expect(page.get_by_text("FOMC & Powell Press", exact=True)).to_be_visible()

            # Kiểm tra mobile 360px không tràn ngang và nút đạt >= 44px.
            page.set_viewport_size({"width": 360, "height": 800})
            assert (
                page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")
                is False
            )
            edit_box = page.get_by_role("link", name="Sửa").bounding_box()
            assert edit_box is not None
            assert edit_box["height"] >= 44.0

            # Xóa sự kiện.
            page.get_by_label("Lý do xóa").fill("Đã kết thúc sự kiện")
            page.get_by_role("button", name="Xóa").click()
            expect(page).to_have_url(f"{base_url}/admin/calendar?notice=deleted")
            expect(
                page.locator("#main-content")
                .get_by_role("status")
                .filter(has_text="Đã xóa sự kiện khỏi lịch nội bộ.")
            ).to_be_visible()
            expect(
                page.locator("#main-content")
                .get_by_role("status")
                .filter(has_text="Chưa có sự kiện nào trong khoảng này.")
            ).to_be_visible()

            owner_ctx.close()
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
