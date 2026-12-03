"""Playwright E2E cho trang Phân tích AI (/admin/ai-analyses và /admin/ai-analyses/{run_id})."""

from __future__ import annotations

import socket
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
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

SESSION_COOKIE = "ai-analyses-e2e-session"
CSRF_TOKEN = "csrf-ai-analyses-e2e"
RUN_VALID_ID = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa1")
RUN_INVALID_ID = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa2")
BOT_ID = UUID("11111111-1111-1111-1111-111111111111")
CREATED_AT = datetime(2026, 12, 3, 9, 30, tzinfo=UTC)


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


class _StubAnalystReviewService:
    def __init__(self) -> None:
        self._runs = [
            {
                "id": str(RUN_VALID_ID),
                "created_at": CREATED_AT,
                "topic_key": "family:H03",
                "valid": True,
                "error": None,
                "error_count": 0,
                "resumed": False,
                "summary": "H03 ổn định trên BTCUSDT khung 15m.",
                "proposal_count": 1,
                "backtest_count": 1,
                "cost_usd": "0.0850",
            },
            {
                "id": str(RUN_INVALID_ID),
                "created_at": CREATED_AT,
                "topic_key": "family:H06",
                "valid": False,
                "error": "ENGINE_TIMEOUT_30S",
                "error_count": 2,
                "resumed": True,
                "summary": "Lượt bị loại do sai lệch số liệu PnL.",
                "proposal_count": 0,
                "backtest_count": 0,
                "cost_usd": "0.1200",
            },
        ]

    async def list_runs(
        self,
        principal: Principal,
        *,
        topic: str | None = None,
        valid: bool | None = None,
    ) -> dict[str, object]:
        del principal
        items = self._runs
        if topic:
            items = [r for r in items if r["topic_key"] == topic]
        if valid is not None:
            items = [r for r in items if bool(r["valid"]) is valid]
        return {"runs": items, "topics": ["family:H03", "family:H06", "family:EMPTY"]}

    async def get_run(self, principal: Principal, run_id: UUID) -> dict[str, object] | None:
        del principal
        if run_id == RUN_INVALID_ID:
            return {
                "id": str(RUN_INVALID_ID),
                "created_at": CREATED_AT,
                "topic_key": "family:H06",
                "engine": "gemini-2.5",
                "model": "gemini-2.5-pro",
                "resumed": True,
                "prompt_version": "v4",
                "output_version": "v2",
                "run_report_hash": "a" * 64,
                "input_sha256": "b" * 64,
                "valid": False,
                "error": "ENGINE_TIMEOUT_30S",
                "cost_usd": "0.1200",
                "tokens_in": 1200,
                "tokens_out": 420,
                "validation_errors": [
                    "findings[0]: số '99' không khớp báo cáo gốc",
                    "proposals[0]: vượt trần rủi ro cho phép",
                ],
                "has_output": True,
                "output": {
                    "confidence": "Thấp",
                    "summary": "Lượt bị loại do sai lệch số liệu PnL.",
                    "findings": [{"statement": "Tỉ lệ thắng ước tính sai lệch.", "refs": ["r1"]}],
                    "hypotheses": [
                        {
                            "statement": "Giảm đòn bẩy khi funding dương cao.",
                            "how_to_test": "Chạy walk-forward 30 ngày.",
                            "refs": ["h1"],
                        }
                    ],
                    "proposals": [
                        {
                            "bot_name": "main-a",
                            "changes": ["risk.per_trade_risk_fraction → 0.001"],
                            "rationale": "Giảm drawdown",
                            "risk": "Tăng số lệnh bỏ lỡ",
                            "refs": ["p1"],
                        }
                    ],
                },
                "backtests": [
                    {
                        "id": "bt-1",
                        "bot_id": str(BOT_ID),
                        "bot_name": "main-a",
                        "changes": ["risk.per_trade_risk_fraction → 0.001"],
                        "notes": ["Đã kiểm định trên 24 lệnh đóng."],
                        "verdict_vi": "Chưa kết luận",
                        "baseline": {"trades": 24, "net_pnl": "-12.50", "max_drawdown": "8.1%"},
                        "variant": {"trades": 24, "net_pnl": "-4.20", "max_drawdown": "4.5%"},
                    }
                ],
                "context": {
                    "macro_blackout": True,
                    "macro_events": ["03/12 20:30 · Bảng lương phi nông nghiệp (NFP)"],
                    "derivatives_count": 1,
                    "derivatives_rows": [
                        {
                            "symbol": "BTCUSDT",
                            "funding": "0.012",
                            "oi_change": "+3.4",
                            "long_short": "1.25",
                            "taker": "1.08",
                        }
                    ],
                    "listing_risks": ["Không có cảnh báo hủy niêm yết."],
                },
            }
        return None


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


def test_ai_analyses_list_filter_and_detail_playwright() -> None:
    """Playwright E2E: danh sách, bộ lọc, trạng thái rỗng, cảnh báo chi tiết & mobile 360px."""
    app = FastAPI()
    app.state.auth_service = _StubAuthService()
    app.state.analyst_review_service = _StubAnalystReviewService()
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

            # 1. Danh sách trên desktop: hiển thị cả lượt Hợp lệ và Lỗi engine.
            page.goto(f"{base_url}/admin/ai-analyses", wait_until="networkidle")
            expect(page.get_by_role("heading", name="Phân tích AI")).to_be_visible()
            expect(page.get_by_role("heading", name="2 lượt gần nhất")).to_be_visible()
            runs_table = page.get_by_role("table", name="Danh sách lượt phân tích AI")
            expect(runs_table.get_by_text("family:H03", exact=True)).to_be_visible()
            expect(runs_table.get_by_text("family:H06", exact=True)).to_be_visible()

            # 2. Lọc theo chủ đề rỗng -> thấy trạng thái rỗng role="status" và nút Xóa lọc.
            page.get_by_label("Chủ đề").select_option("family:EMPTY")
            page.get_by_role("button", name="Lọc lượt phân tích").click()
            expect(page.locator("#main-content").get_by_role("status")).to_contain_text(
                "Chưa có lượt phân tích nào khớp bộ lọc."
            )
            page.get_by_role("link", name="Xóa lọc").click()
            expect(page.get_by_role("heading", name="2 lượt gần nhất")).to_be_visible()

            # 3. Lọc theo "Bị loại" -> mở trang chi tiết lượt bị loại.
            page.get_by_label("Kết quả kiểm tra").select_option("no")
            page.get_by_role("button", name="Lọc lượt phân tích").click()
            expect(page.get_by_role("heading", name="1 lượt gần nhất")).to_be_visible()
            page.get_by_role("link", name="Xem chi tiết").click()
            expect(page).to_have_url(f"{base_url}/admin/ai-analyses/{RUN_INVALID_ID}")

            # 4. Kiểm tra cảnh báo role="alert" cho lỗi engine và lỗi kiểm tra số liệu.
            alerts = page.locator("#main-content [role='alert']")
            expect(alerts).to_have_count(2)
            expect(alerts.nth(0)).to_contain_text("ENGINE_TIMEOUT_30S")
            expect(alerts.nth(1)).to_contain_text("findings[0]: số '99' không khớp báo cáo gốc")

            # Mở 2 khối details (backtest & bối cảnh) để xác nhận bảng & dữ liệu hiển thị.
            page.get_by_role("heading", name="Kết quả backtest đề xuất (1)").click()
            expect(page.get_by_text("Chưa kết luận", exact=True)).to_be_visible()
            page.get_by_role("heading", name="Bối cảnh đã đưa AI").click()
            expect(page.get_by_text("đang trong khoảng cấm", exact=True)).to_be_visible()
            expect(page.get_by_text("BTCUSDT", exact=True)).to_be_visible()

            # 5. Kiểm tra mobile 360px không tràn ngang trên cả danh sách và chi tiết.
            page.set_viewport_size({"width": 360, "height": 800})
            assert (
                page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")
                is False
            )
            page.goto(f"{base_url}/admin/ai-analyses?topic=family:H06", wait_until="networkidle")
            reset_box = page.get_by_role("link", name="Xóa lọc").bounding_box()
            assert reset_box is not None
            assert reset_box["height"] >= 44.0
            assert (
                page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")
                is False
            )

            context.close()
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
