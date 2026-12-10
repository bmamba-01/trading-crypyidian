"""Playwright E2E cho WP-04F Task 6 (CRY-484): trang lịch sử thông báo, detail & deep link."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated
from urllib.parse import parse_qs, quote
from uuid import UUID, uuid4

import pytest
import uvicorn
from fastapi import FastAPI, Query, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from playwright.sync_api import Page, sync_playwright

from tests.e2e.csp_harness import (
    browser_violations,  # noqa: F401
    install_security_headers,
    watch_browser_violations,
)
from trading_bot.admin.owner_notifications_router import (
    _OWNER_READ_POLICY,
)
from trading_bot.admin.owner_notifications_router import (
    html_router as owner_notifications_html_router,
)
from trading_bot.admin.session_redirect import safe_next_path
from trading_bot.application.owner_notifications import (
    OwnerNotificationItem,
    OwnerNotificationPage,
)
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.router import current_identity
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity
from trading_bot.config.settings import AppSettings

pytestmark = pytest.mark.usefixtures("browser_violations")

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = ROOT / "src/trading_bot/templates"
STATIC_DIR = ROOT / "src/trading_bot/static"

WS_A = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
WS_B = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
OWNER_COOKIE = "owner-session-484"
OP_COOKIE = "op-session-484"


class _DummyUow:
    def __init__(self, sessions: object, **kwargs: object) -> None:
        del sessions, kwargs
        self.session = object()

    async def __aenter__(self) -> _DummyUow:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None


def _make_items() -> list[OwnerNotificationItem]:
    t0 = datetime(2026, 12, 2, 3, 0, tzinfo=UTC)
    items: list[OwnerNotificationItem] = []
    for i in range(25):
        eid = UUID(int=1000 + i)
        cat = "approval" if i == 0 else "runtime"
        ev_type = "approval.requested" if i == 0 else "bot.paused"
        title = "Yêu cầu phê duyệt mới" if i == 0 else f"Tạm dừng bot #{i}"
        status = "DEAD" if i == 1 else "SENT"
        items.append(
            OwnerNotificationItem(
                event_id=eid,
                event_type=ev_type,
                category=cat,
                title_vi=title,
                mode="PAPER",
                reason=f"Lý do vận hành #{i}",
                admin_link=f"/admin/notifications/{eid}",
                aggregate_type="bot_instance",
                aggregate_id=uuid4(),
                occurred_at=t0 - timedelta(seconds=i),
                created_at=t0 - timedelta(seconds=i),
                delivery_mode="TELEGRAM_PUSH",
                delivery_status=status,
                delivery_attempts=1,
                delivery_last_error_code="TELEGRAM_TIMEOUT" if i == 1 else None,
                delivery_completed_at=t0 - timedelta(seconds=i),
                summary_fields={"entry_state": "PAUSED"},
            )
        )
    return items


@pytest.fixture
def notif_server(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[str, list[OwnerNotificationItem]]]:
    items = _make_items()
    cross_ws_event_id = UUID(int=9999)
    now = datetime.now(UTC)

    owner_ident = AuthIdentity(
        principal=Principal(
            user_id=UUID(int=1),
            membership_id=UUID(int=2),
            workspace_id=WS_A,
            roles=frozenset({Role.OWNER}),
            mfa_verified_at=now,
            mfa_method=MfaMethod.TOTP,
            session_id=uuid4(),
        ),
        email="owner@crypidian.io",
    )
    op_ident = AuthIdentity(
        principal=Principal(
            user_id=UUID(int=3),
            membership_id=UUID(int=4),
            workspace_id=WS_A,
            roles=frozenset({Role.OPERATOR}),
            mfa_verified_at=now,
            mfa_method=MfaMethod.TOTP,
            session_id=uuid4(),
        ),
        email="operator@crypidian.io",
    )

    monkeypatch.setattr("trading_bot.admin.owner_notifications_router.UnitOfWork", _DummyUow)

    async def _fake_list(
        session: object,
        *,
        workspace_id: UUID,
        membership_id: UUID,
        cursor: str | None = None,
        limit: int = 20,
        category: str | None = None,
        delivery_status: str | None = None,
    ) -> OwnerNotificationPage:
        del session, workspace_id, membership_id
        filtered = list(items)
        if category:
            filtered = [x for x in filtered if x.category == category]
        if delivery_status:
            filtered = [x for x in filtered if x.delivery_status == delivery_status]
        offset = int(cursor) if cursor else 0
        page_slice = filtered[offset : offset + limit]
        nxt = str(offset + limit) if offset + limit < len(filtered) else None
        return OwnerNotificationPage(items=tuple(page_slice), next_cursor=nxt)

    async def _fake_get(
        session: object,
        *,
        workspace_id: UUID,
        membership_id: UUID,
        event_id: UUID,
    ) -> OwnerNotificationItem | None:
        del session, workspace_id, membership_id
        if event_id == cross_ws_event_id:
            return None
        return next((x for x in items if x.event_id == event_id), None)

    monkeypatch.setattr(
        "trading_bot.admin.owner_notifications_router.list_owner_notifications",
        _fake_list,
    )
    monkeypatch.setattr(
        "trading_bot.admin.owner_notifications_router.get_owner_notification",
        _fake_get,
    )

    app = FastAPI()
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.filters.update(
        label_vi=lambda v: str(v),
        local_time=lambda v: str(v),
        number_vi=lambda v: str(v),
        number2_vi=lambda v: str(v),
        local_minute=lambda v: str(v),
        pnl_tone=lambda v: "neutral",
    )
    app.state.templates = templates
    app.state.session_factory = object()
    app.state.settings = AppSettings(app_env="local", session_idle_timeout_minutes=30)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(owner_notifications_html_router)
    install_security_headers(app)

    def _resolve_cookie(request: Request) -> AuthIdentity:
        token = request.cookies.get("session")
        if token == OWNER_COOKIE:
            return owner_ident
        if token == OP_COOKIE:
            return op_ident
        raise AuthenticationFailure(401, "Chưa đăng nhập.")

    app.dependency_overrides[current_identity] = _resolve_cookie
    if _OWNER_READ_POLICY.dependency is not None:
        app.dependency_overrides[_OWNER_READ_POLICY.dependency] = _resolve_cookie

    @app.get("/admin/login", response_class=HTMLResponse)
    def login_get(next_url: Annotated[str, Query(alias="next")] = "/admin") -> HTMLResponse:
        safe = safe_next_path(next_url) or "/admin"
        return HTMLResponse(
            f"""<!doctype html><html lang="vi"><body>
            <h1>Đăng nhập Admin</h1>
            <form method="post" action="/admin/login">
              <input type="hidden" name="next" value="{safe}">
              <button type="submit" id="login-submit">Đăng nhập Owner</button>
            </form></body></html>"""
        )

    @app.post("/admin/login")
    async def login_post(request: Request) -> Response:
        body = (await request.body()).decode("utf-8")
        values = parse_qs(body)
        next_val = values.get("next", ["/admin"])[0]
        safe = safe_next_path(next_val) or "/admin"
        resp = Response(status_code=303, headers={"Location": safe})
        resp.set_cookie("session", OWNER_COOKIE, httponly=True, path="/")
        return resp

    @app.get("/admin/telegram", response_class=HTMLResponse)
    def telegram_page(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="admin/telegram_bindings.html",
            context={"identity": owner_ident, "csrf_token": "csrf", "bindings": []},
        )

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(50):
        if server.started:
            break
        time.sleep(0.05)

    yield f"http://127.0.0.1:{port}", items
    server.should_exit = True
    thread.join(timeout=5)


def test_owner_notifications_playwright_desktop_mobile_and_deep_link(
    notif_server: tuple[str, list[OwnerNotificationItem]],
) -> None:
    base_url, items = notif_server
    target_event = items[0]

    with sync_playwright() as p:
        browser = p.chromium.launch()
        # 1. Visitor chưa đăng nhập mở deep link -> login -> quay đúng detail event
        anon_ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        anon_page: Page = anon_ctx.new_page()
        watch_browser_violations(anon_page)
        anon_page.goto(f"{base_url}/admin/notifications/{target_event.event_id}")
        assert (
            f"/admin/login?next={quote(f'/admin/notifications/{target_event.event_id}', safe='')}"
            in anon_page.url
        )
        anon_page.click("#login-submit")
        anon_page.wait_for_url(f"{base_url}/admin/notifications/{target_event.event_id}")
        assert target_event.title_vi in anon_page.content()
        assert "chat_id" not in anon_page.content()

        # 2. Owner xem list mặc định 20 + pagination + filter
        anon_page.goto(f"{base_url}/admin/notifications")
        assert anon_page.locator(".notif-list > li").count() == 20
        with anon_page.expect_navigation():
            anon_page.click("text=Trang tiếp theo")
        assert anon_page.locator(".notif-list > li").count() == 5

        anon_page.select_option("#notif-category", "approval")
        with anon_page.expect_navigation():
            anon_page.click("button:has-text('Lọc')")
        assert anon_page.locator(".notif-list > li").count() == 1
        assert "Yêu cầu phê duyệt mới" in anon_page.content()

        # 3. Cross-workspace event -> 404
        resp_cross = anon_page.goto(f"{base_url}/admin/notifications/{UUID(int=9999)}")
        assert resp_cross is not None
        assert resp_cross.status == 404

        # 4. /admin/telegram có link tới /admin/notifications
        anon_page.goto(f"{base_url}/admin/telegram")
        assert anon_page.locator("a[href='/admin/notifications']").count() >= 1
        anon_ctx.close()

        # 5. Non-Owner bị chặn 403
        op_ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        op_ctx.add_cookies([{"name": "session", "value": OP_COOKIE, "url": base_url}])
        op_page = op_ctx.new_page()
        resp_op = op_page.goto(f"{base_url}/admin/notifications")
        assert resp_op is not None
        assert resp_op.status == 403
        op_ctx.close()

        # 6. Mobile layout (390x844) không tràn ngang
        mob_ctx = browser.new_context(viewport={"width": 390, "height": 844})
        mob_ctx.add_cookies([{"name": "session", "value": OWNER_COOKIE, "url": base_url}])
        mob_page = mob_ctx.new_page()
        watch_browser_violations(mob_page)
        mob_page.goto(f"{base_url}/admin/notifications")
        assert mob_page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        mob_page.goto(f"{base_url}/admin/notifications/{target_event.event_id}")
        assert mob_page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        back_box = mob_page.get_by_role("link", name="Quay lại danh sách").bounding_box()
        assert back_box is not None
        assert back_box["height"] >= 44.0

        # Kiểm tra cảnh báo role="alert" khi thông báo ở trạng thái DEAD có mã lỗi
        dead_event = items[1]
        mob_page.goto(f"{base_url}/admin/notifications/{dead_event.event_id}")
        alert_el = mob_page.locator("#main-content").get_by_role("alert")
        alert_el.wait_for(state="visible")
        assert "TELEGRAM_TIMEOUT" in (alert_el.text_content() or "")
        assert mob_page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        mob_ctx.close()

        browser.close()
