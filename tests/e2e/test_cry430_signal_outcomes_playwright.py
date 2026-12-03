"""Playwright E2E cho trang Kết quả tín hiệu (/admin/signal-outcomes)."""

from __future__ import annotations

import socket
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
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
from trading_bot.domain.strategy.signal_outcome_summary import (
    OutcomeRow,
    bucket_labels,
    group_summaries,
    repeated_wrong,
    summarize,
)

pytestmark = pytest.mark.usefixtures("browser_violations")

SESSION_COOKIE = "signal-outcomes-e2e-session"
CSRF_TOKEN = "csrf-signal-outcomes-e2e"
BOT_ID = UUID("11111111-1111-1111-1111-111111111111")
CREATED = datetime(2026, 12, 3, 8, 15, tzinfo=UTC)


def _row(*, label_value: int | None, outcome_r: str | None, status: str = "SCORED") -> OutcomeRow:
    return OutcomeRow(
        status=status,
        label=label_value,
        outcome_r=Decimal(outcome_r) if outcome_r is not None else None,
        mfe_r=Decimal("1.10") if outcome_r is not None else None,
        mae_r=Decimal("-0.40") if outcome_r is not None else None,
        first_touch="TP1" if label_value == 1 else "SL",
        same_bar_conflict=label_value == -1,
    )


@dataclass
class _StubAuthService:
    async def authenticate(self, cookie_value: str | None) -> AuthIdentity:
        if cookie_value != SESSION_COOKIE:
            raise AuthenticationFailure(401, "Phiên không hợp lệ")
        principal = Principal(
            workspace_id=UUID("22222222-2222-2222-2222-222222222222"),
            user_id=UUID("33333333-3333-3333-3333-333333333333"),
            membership_id=UUID("44444444-4444-4444-4444-444444444444"),
            roles=frozenset({Role.ANALYST_REVIEWER}),
            session_id=uuid4(),
            mfa_verified_at=datetime.now(UTC),
            mfa_method=MfaMethod.TOTP,
        )
        return AuthIdentity(email="analyst@crypidian.io", principal=principal)

    async def issue_csrf_token(self, cookie_value: str | None) -> str:
        await self.authenticate(cookie_value)
        return CSRF_TOKEN

    async def verify_csrf(self, cookie_value: str | None, csrf_token: str | None) -> None:
        await self.authenticate(cookie_value)
        if csrf_token != CSRF_TOKEN:
            raise AuthenticationFailure(403, "CSRF không hợp lệ")


class _StubSignalOutcomeReviewService:
    async def overview(
        self,
        principal: Principal,
        *,
        bot_id: UUID | None = None,
        release: str | None = None,
        symbol: str | None = None,
        timeframe: str | None = None,
        horizon: int = 4,
        period: str = "30",
    ) -> dict[str, Any]:
        del principal
        empty = symbol == "ETHUSDT"
        rows = (
            []
            if empty
            else [
                _row(label_value=1, outcome_r="1.50"),
                _row(label_value=1, outcome_r="1.20"),
                _row(label_value=-1, outcome_r="-1.00"),
                _row(label_value=0, outcome_r="0.00"),
            ]
        )
        recent = (
            []
            if empty
            else [
                {
                    "signal_at": CREATED,
                    "bot_name": "main-a",
                    "release": "h03-v4-15m",
                    "symbol": "BTCUSDT",
                    "timeframe": "15m",
                    "direction": "Mua",
                    "status": "Đã chấm",
                    "touch": "SL trước",
                    "conflict": True,
                    "outcome_r": "-1.00R",
                    "mfe_r": "+0.45R",
                    "mae_r": "-1.10R",
                    "label": "Sai",
                    "label_value": -1,
                    "delivery": "Đã gửi",
                }
            ]
        )
        return {
            "filters": {
                "bot_id": str(bot_id) if bot_id else "",
                "release": release or "",
                "symbol": symbol or "",
                "timeframe": timeframe or "",
                "horizon": horizon,
                "period": period,
            },
            "options": {
                "bots": [{"id": str(BOT_ID), "name": "main-a"}],
                "releases": ["h03-v4-15m"],
                "symbols": ["BTCUSDT", "ETHUSDT"],
                "timeframes": ["15m"],
                "horizons": [1, 4, 24],
                "periods": ["7", "30", "90"],
            },
            "method_version": "sig-outcome-v2",
            "truncated": not empty,
            "summary": summarize(rows),
            "bucket_labels": bucket_labels(),
            "by_setup": [] if empty else group_summaries([("h03-v4-15m · 15m", r) for r in rows]),
            "by_delivery": (
                [] if empty else group_summaries([("Đã gửi", rows[0]), ("Bị lọc", rows[2])])
            ),
            "by_symbol": [] if empty else group_summaries([("BTCUSDT", r) for r in rows]),
            "repeated_wrong": (
                []
                if empty
                else repeated_wrong([("h03-v4-15m · BTCUSDT · long", rows[2])] * 2, min_wrong=2)
            ),
            "recent": recent,
        }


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


def test_signal_outcomes_filters_disclosures_dialog_and_responsive_playwright() -> None:
    """Playwright E2E: tổng quan KPI, cảnh báo truncated, dialog danh sách, lọc & mobile 360px."""
    app = FastAPI()
    app.state.auth_service = _StubAuthService()
    app.state.signal_outcome_review_service = _StubSignalOutcomeReviewService()
    app.state.login_limiter = SharedAuthRateLimiter()
    app.state.settings = AppSettings(app_env="local", session_idle_timeout_minutes=30)
    app.state.templates = Jinja2Templates(directory="src/trading_bot/templates")
    install_security_headers(app)
    app.mount("/static", StaticFiles(directory="src/trading_bot/static"), name="static")
    app.include_router(admin_web_router)

    port = _free_port()
    server, thread = _run_server(app, port)
    base_url = f"http://127.0.0.1:{port}"

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = browser.new_context(viewport={"width": 1280, "height": 800})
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

            # 1. Tổng quan desktop: KPI, cảnh báo truncated role="status", mở bảng details & dialog.
            page.goto(f"{base_url}/admin/signal-outcomes", wait_until="networkidle")
            expect(page.get_by_role("heading", name="Kết quả tín hiệu")).to_be_visible()
            expect(page.get_by_test_id("so-signals")).to_have_text("4")
            expect(
                page.locator("#main-content")
                .get_by_role("status")
                .filter(has_text="Chỉ tính 4 tín hiệu mới nhất; thu hẹp bộ lọc để xem đủ.")
            ).to_be_visible()

            page.get_by_role("heading", name="Tín hiệu sai lặp lại").click()
            expect(page.get_by_text("h03-v4-15m · BTCUSDT · long", exact=True)).to_be_visible()

            # Mở dialog danh sách gần nhất, kiểm tra badge cùng nến & đóng dialog.
            page.get_by_role("button", name="Mở danh sách 1 tín hiệu gần nhất").click()
            dialog = page.get_by_role("dialog", name="1 tín hiệu gần nhất")
            expect(dialog).to_be_visible()
            expect(dialog.get_by_text("cùng nến", exact=True)).to_be_visible()
            dialog.get_by_role("button", name="Đóng danh sách tín hiệu").click()
            expect(dialog).not_to_be_visible()

            # 2. Lọc theo ETHUSDT (rỗng) -> thấy trạng thái rỗng role="status" và nút Xóa lọc.
            page.locator(
                'form[aria-label="Lọc kết quả tín hiệu"] select[name="symbol"]'
            ).select_option("ETHUSDT")
            page.get_by_role("button", name="Lọc kết quả tín hiệu").click()
            expect(
                page.locator("#main-content")
                .get_by_role("status")
                .filter(has_text="Chưa có tín hiệu nào được chấm khớp bộ lọc.")
            ).to_be_visible()

            # Mobile 360px: nút Xóa lọc >= 44px và không tràn ngang.
            page.set_viewport_size({"width": 360, "height": 800})
            reset_link = page.get_by_role("link", name="Xóa lọc")
            reset_box = reset_link.bounding_box()
            assert reset_box is not None
            assert reset_box["height"] >= 44.0
            assert (
                page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")
                is False
            )

            # Bấm Xóa lọc khôi phục danh sách.
            reset_link.click()
            expect(page.get_by_test_id("so-signals")).to_have_text("4")
            assert (
                page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")
                is False
            )

            context.close()
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
