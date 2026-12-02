"""Playwright cho lịch sử Owner, deep link an toàn và bố cục mobile."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
import uvicorn
from playwright.sync_api import Browser, Page, expect, sync_playwright

from tests.e2e.csp_harness import (
    browser_violations,  # noqa: F401 - fixture nạp qua usefixtures
    watch_browser_violations,
)
from trading_bot.admin import owner_notifications_router as notification_pages
from trading_bot.app import create_app
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity, LoginResult
from trading_bot.config.settings import AppSettings

pytestmark = pytest.mark.usefixtures("browser_violations")

SESSION_VALUE = "notification-page-e2e-cookie"
CSRF = "notification-page-e2e-csrf"
WORKSPACE = UUID("9b2299f1-a58e-45c7-b0ad-83feb0862510")
OTHER_WORKSPACE = UUID("4c338ef2-b69f-46c8-a9be-5220f7977353")
MEMBERSHIP = UUID("a93c4b18-f76c-4cfb-9bad-9e0aee5ccadc")
USER = UUID("d33fa90f-697d-43bd-8b8f-0a89f3e97f57")
EVENT = UUID("4b17e9f1-2d77-44a7-a9cf-d372f547e573")
NEXT_CURSOR = "owner-notification-next-cursor"


class _UnitOfWork:
    def __init__(self, *_args: object, **_kwargs: object) -> None:
        self.session = object()

    async def __aenter__(self) -> _UnitOfWork:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None


class _SwitchableAuth:
    def __init__(self) -> None:
        self.expired = False
        self.role = Role.OWNER
        self.workspace_id = WORKSPACE

    async def authenticate(self, cookie: str | None) -> AuthIdentity:
        if self.expired or cookie != SESSION_VALUE:
            raise AuthenticationFailure(401, "Phiên đăng nhập không hợp lệ hoặc đã hết hạn")
        principal = Principal(
            workspace_id=self.workspace_id,
            membership_id=MEMBERSHIP,
            user_id=USER,
            roles=frozenset({self.role}),
            mfa_verified_at=datetime.now(UTC),
            mfa_method=MfaMethod.TOTP,
        )
        return AuthIdentity(principal=principal, email="owner@example.test")

    async def issue_csrf_token(self, _cookie: str | None) -> str:
        return CSRF

    async def verify_csrf(self, _cookie: str | None, token: str | None) -> None:
        if token != CSRF:
            raise AuthenticationFailure(403, "Mã CSRF không hợp lệ")

    async def reauthenticate(self, _cookie: str | None, **_arguments: str) -> None:
        raise AuthenticationFailure(401, "Thông tin xác thực không hợp lệ")

    async def login(self, **_arguments: str) -> LoginResult:
        self.expired = False
        return LoginResult(
            cookie_value=SESSION_VALUE,
            csrf_token=CSRF,
            principal=Principal(
                workspace_id=self.workspace_id,
                membership_id=MEMBERSHIP,
                user_id=USER,
                roles=frozenset({self.role}),
                mfa_verified_at=datetime.now(UTC),
                mfa_method=MfaMethod.TOTP,
            ),
            email="owner@example.test",
        )


def _notification(index: int = 0) -> dict[str, object]:
    event_id = EVENT if index == 0 else UUID(int=EVENT.int + index)
    return {
        "event_id": str(event_id),
        "event_type": "approval.approved",
        "category": "approval",
        "title_vi": "Đã phê duyệt thay đổi" if index == 0 else f"Thông báo {index + 1}",
        "aggregate_type": "approval_request",
        "aggregate_id": str(event_id),
        "occurred_at": "2026-12-01T08:30:00+00:00",
        "created_at": "2026-12-01T08:30:00+00:00",
        "reason": "Đã ẩn bí mật trong nội dung",
        "action": "publish",
        "status": "APPROVED",
        "environment": "PAPER",
        "subject_type": "strategy_release",
        "delivery_status": "SENT",
        "delivery_attempts": 1,
        "delivery_completed_at": "2026-12-01T08:30:02+00:00",
    }


@pytest.fixture
def server(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[str, _SwitchableAuth, list[dict[str, object]]]]:
    app = create_app(AppSettings(app_env="test", allowed_hosts="127.0.0.1,localhost"))
    auth = _SwitchableAuth()
    list_calls: list[dict[str, object]] = []
    monkeypatch.setattr(notification_pages, "UnitOfWork", _UnitOfWork)

    async def list_stub(_session: object, **kwargs: object) -> dict[str, object]:
        list_calls.append(kwargs)
        if kwargs.get("cursor") == NEXT_CURSOR:
            return {"items": [_notification(20)], "next_cursor": None}
        return {"items": [_notification(index) for index in range(20)], "next_cursor": NEXT_CURSOR}

    async def detail_stub(_session: object, **kwargs: object) -> dict[str, object] | None:
        if (
            kwargs["workspace_id"] == WORKSPACE
            and kwargs["membership_id"] == MEMBERSHIP
            and kwargs["event_id"] == EVENT
        ):
            return _notification()
        return None

    monkeypatch.setattr(notification_pages, "list_owner_notifications", list_stub)
    monkeypatch.setattr(notification_pages, "get_owner_notification", detail_stub)
    app.state.session_factory = object()

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    uv = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False)
    )
    thread = threading.Thread(target=uv.run, daemon=True)
    thread.start()
    time.sleep(0.6)
    app.state.auth_service = auth
    app.state.session_factory = object()
    yield f"http://127.0.0.1:{port}", auth, list_calls
    uv.should_exit = True
    thread.join(timeout=3)


def _login(page: Page) -> None:
    page.get_by_label("Mã không gian làm việc").fill("paper-workspace")
    page.get_by_label("Địa chỉ thư điện tử").fill("owner@example.test")
    page.get_by_label("Mật khẩu").fill("not-a-real-password")
    page.get_by_label("Mã xác thực 6 chữ số").fill("123456")
    page.get_by_role("button", name="Đăng nhập").click()


def _next_param(url: str) -> str | None:
    values = parse_qs(urlsplit(url).query).get("next")
    return values[0] if values else None


def _authenticated_page(browser: Browser, base: str, viewport: dict[str, int]) -> Page:
    context = browser.new_context(viewport=viewport)
    context.add_cookies([{"name": "crypidian_session", "value": SESSION_VALUE, "url": base}])
    return context.new_page()


def test_owner_history_shows_twenty_items_and_filters_survive_pagination(
    server: tuple[str, _SwitchableAuth, list[dict[str, object]]],
) -> None:
    base, _auth, calls = server
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = _authenticated_page(browser, base, {"width": 1280, "height": 900})
        watch_browser_violations(page)

        response = page.goto(
            f"{base}/admin/notifications?category=approval&delivery_status=SENT",
            wait_until="domcontentloaded",
        )
        assert response is not None
        assert response.status == 200
        expect(page.get_by_role("heading", name="Lịch sử thông báo")).to_be_visible()
        expect(page.locator(".notification-row")).to_have_count(20)
        expect(page.locator("#notification-category")).to_have_value("approval")
        expect(page.locator("#notification-delivery")).to_have_value("SENT")
        assert calls[-1]["limit"] == 20
        assert calls[-1]["category"] == "approval"
        assert calls[-1]["delivery_status"] == "SENT"

        page.get_by_role("link", name="Xem thông báo cũ hơn").click()
        page.wait_for_url("**/admin/notifications?cursor=**")
        assert urlsplit(page.url).query.startswith("cursor=")
        assert "category=approval" in page.url
        assert "delivery_status=SENT" in page.url
        assert calls[-1]["cursor"] == NEXT_CURSOR
        expect(page.locator(".notification-row")).to_have_count(1)
        expect(page.get_by_role("link", name="Xem thông báo cũ hơn")).to_have_count(0)
        browser.close()


def test_owner_detail_renders_only_sanitized_event_fields(
    server: tuple[str, _SwitchableAuth, list[dict[str, object]]],
) -> None:
    base, _auth, _calls = server
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = _authenticated_page(browser, base, {"width": 1280, "height": 860})
        watch_browser_violations(page)

        response = page.goto(f"{base}/admin/notifications/{EVENT}", wait_until="domcontentloaded")
        assert response is not None
        assert response.status == 200
        expect(page.get_by_role("heading", name="Đã phê duyệt thay đổi")).to_be_visible()
        expect(page.get_by_text("Đã ẩn bí mật trong nội dung")).to_be_visible()
        expect(page.get_by_text("Gửi thành công").first).to_be_visible()
        assert "telegram_chat_id" not in page.content()
        assert "telegram_user_id" not in page.content()
        assert "raw_diff" not in page.content()
        browser.close()


def test_guest_login_returns_to_exact_notification_detail(
    server: tuple[str, _SwitchableAuth, list[dict[str, object]]],
) -> None:
    base, auth, _calls = server
    auth.expired = True
    target = f"/admin/notifications/{EVENT}"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_context().new_page()
        watch_browser_violations(page)

        page.goto(f"{base}{target}", wait_until="domcontentloaded")
        assert urlsplit(page.url).path == "/admin/login"
        assert _next_param(page.url) == target
        expect(page.locator('input[name="next"]')).to_have_value(target)
        _login(page)
        page.wait_for_url(f"{base}{target}")
        expect(page.get_by_role("heading", name="Đã phê duyệt thay đổi")).to_be_visible()
        browser.close()


def test_non_owner_is_denied_cross_workspace_is_404_and_mobile_has_no_horizontal_overflow(
    server: tuple[str, _SwitchableAuth, list[dict[str, object]]],
) -> None:
    base, auth, _calls = server
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = _authenticated_page(browser, base, {"width": 375, "height": 812})
        watch_browser_violations(page)

        auth.role = Role.OPERATOR
        denied = page.request.get(f"{base}/admin/notifications")
        assert denied.status == 403

        auth.role = Role.OWNER
        auth.workspace_id = OTHER_WORKSPACE
        missing = page.request.get(f"{base}/admin/notifications/{EVENT}")
        assert missing.status == 404
        assert missing.headers.get("cache-control") == "no-store"

        auth.workspace_id = WORKSPACE
        page.goto(f"{base}/admin/notifications", wait_until="domcontentloaded")
        expect(page.get_by_role("heading", name="Lịch sử thông báo")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        browser.close()
