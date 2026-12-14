"""Kiểm thử ma trận tham số & bộ lọc cho toàn bộ các trang Admin Web (trừ /admin/live)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

from trading_bot.adapters.database.repositories.bot_reports import ReportChartBot
from trading_bot.admin.backtest_replay_router import router as backtest_replay_router
from trading_bot.admin.learning_model_registry_page_router import (
    router as learning_model_registry_page_router,
)
from trading_bot.admin.web_router import router as web_router
from trading_bot.application.bot_reporting import MarketChartScope
from trading_bot.auth.cookies import SESSION_COOKIE_BASE_NAME
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.service import AuthIdentity
from trading_bot.config.settings import AppSettings

WORKSPACE_ID = UUID("11111111-1111-1111-1111-111111111111")
BOT_ID = UUID("22222222-2222-2222-2222-222222222222")
EVENT_ID = UUID("33333333-3333-3333-3333-333333333333")
ARTIFACT_ID = UUID("44444444-4444-4444-4444-444444444444")
NOW = datetime(2026, 12, 12, 6, 0, tzinfo=UTC)


@dataclass
class _StubAuthService:
    identity: AuthIdentity

    async def authenticate(self, session_token: str | None) -> AuthIdentity:
        del session_token
        return self.identity

    async def issue_csrf_token(self, session_token: str | None) -> str:
        del session_token
        return "csrf-token-matrix"


def _build_client() -> TestClient:
    principal = Principal(
        user_id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
        membership_id=UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"),
        workspace_id=WORKSPACE_ID,
        roles=frozenset({Role.OWNER}),
        mfa_method=MfaMethod.TOTP,
        mfa_verified_at=NOW,
    )
    identity = AuthIdentity(
        principal=principal,
        email="owner@crypidian.local",
    )

    app = FastAPI()
    app.state.settings = AppSettings(app_env="local", session_idle_timeout_minutes=30)
    app.state.templates = Jinja2Templates(directory="src/trading_bot/templates")
    app.state.auth_service = _StubAuthService(identity)

    # Bot admin service
    bot_obj = {
        "id": str(BOT_ID),
        "name": "Bot Matrix",
        "mode": "PAPER",
        "status": "RUNNING",
        "enabled": True,
        "watchlist": ["BTCUSDT", "ETHUSDT"],
        "symbols": ["BTCUSDT", "ETHUSDT"],
        "strategy_release_id": "strat-v1",
        "timeframe": "1h",
        "updated_at": NOW.isoformat(),
        "account": {"id": str(uuid4()), "name": "Paper 1", "mode": "PAPER"},
    }
    bot_admin = AsyncMock()
    bot_admin.list_bots.return_value = [bot_obj]
    app.state.bot_admin_service = bot_admin

    # Report service (CSV export)
    report_service = AsyncMock()
    report_service.get_workspace_report.return_value = SimpleNamespace(
        as_dict=lambda: {
            "scope": "workspace",
            "mode": "PAPER",
            "window": {"start": NOW.isoformat(), "end": (NOW + timedelta(days=1)).isoformat()},
            "bots": [],
            "trades": [],
            "totals": {},
            "report_hash": "a" * 64,
        }
    )
    report_service.get_bot_report.return_value = SimpleNamespace(
        as_dict=lambda: {
            "scope": "bot",
            "bot_id": str(BOT_ID),
            "mode": "PAPER",
            "window": {"start": NOW.isoformat(), "end": (NOW + timedelta(days=1)).isoformat()},
            "trades": [
                {
                    "trade_id": str(uuid4()),
                    "bot_id": str(BOT_ID),
                    "symbol": "BTCUSDT",
                    "side": "LONG",
                    "timeframe": "1h",
                    "strategy_release_id": "strat-v1",
                    "strategy_id": "strat-v1",
                    "quote_asset": "USDT",
                    "opened_at": "2026-12-07T01:00:00+00:00",
                    "closed_at": "2026-12-07T02:00:00+00:00",
                    "entry_price": "90000",
                    "exit_price": "91000",
                    "quantity": "0.1",
                    "net_pnl": "100",
                    "realized_pnl": "100",
                    "fees": "1",
                    "funding": "0",
                    "r_multiple": "1.5",
                    "exit_reason": "TAKE_PROFIT",
                    "session_name": "ASIA",
                    "fills": [],
                }
            ],
            "totals": {},
            "report_hash": "b" * 64,
        }
    )
    report_service.get_market_chart_scope.return_value = MarketChartScope(
        [ReportChartBot(BOT_ID, "Bot thử", "ENABLED")], {"BTCUSDT": ["1h"]}, {}
    )
    report_service.get_market_bars.return_value = []
    report_service.get_latest_signal.return_value = None
    report_service.get_market_overview.return_value = None
    report_service.get_setup_board.return_value = []
    report_service.get_trade_history.return_value = []
    report_service.get_decision_log.return_value = {"decisions": []}
    report_service.get_macro_h06_status.return_value = {"upcoming": []}
    report_service.list_symbol_setups.return_value = []
    report_service.get_market_insights.return_value = None
    report_service.get_market_chart.return_value = {
        "bot_id": str(BOT_ID),
        "symbol": "BTCUSDT",
        "timeframe": "1h",
        "candles": [],
        "trades": [],
        "decisions": [],
        "open_orders": [],
    }
    app.state.bot_reporting_service = report_service

    # Market scanner
    scanner_service = AsyncMock()
    scanner_service.scan.return_value = {
        "timeframe": "15m",
        "as_of": NOW.isoformat(),
        "rows": [],
        "excluded": [],
        "summary": {"total": 0, "matched": 0, "excluded": 0},
    }
    scanner_service.recent_runs.return_value = []
    app.state.market_scanner_service = scanner_service

    # Economic calendar
    cal_service = AsyncMock()
    cal_service.list_between.return_value = [
        {
            "id": str(EVENT_ID),
            "title": "CPI US",
            "currency": "USD",
            "impact": "HIGH",
            "event_at": (NOW + timedelta(days=1)).isoformat(),
            "timezone": "UTC",
            "notes": "",
        }
    ]
    app.state.economic_calendar_service = cal_service

    # Analyst review
    analyst_service = AsyncMock()
    analyst_service.list_runs.return_value = {
        "runs": [],
        "topics": ["macro"],
        "topic": None,
        "valid": None,
        "summary": {"total": 0, "valid": 0, "invalid": 0},
    }
    app.state.analyst_review_service = analyst_service

    # Signal outcome review
    outcome_service = AsyncMock()
    outcome_service.overview.return_value = {
        "filters": {
            "bot_id": "",
            "release": "",
            "symbol": "",
            "timeframe": "",
            "horizon": 4,
            "period": "30",
        },
        "options": {
            "bots": [{"id": str(BOT_ID), "name": "Bot Matrix"}],
            "releases": ["strat-v1"],
            "symbols": ["BTCUSDT"],
            "timeframes": ["1h"],
            "horizons": [4, 12],
            "periods": ["7", "30"],
        },
        "method_version": "v1",
        "truncated": False,
        "summary": {
            "count": 0,
            "evaluated": 0,
            "pending": 0,
            "win": 0,
            "loss": 0,
            "flat": 0,
            "win_rate": None,
            "avg_r": None,
            "expectancy_r": None,
        },
        "bucket_labels": {},
        "by_setup": [],
        "by_delivery": [],
        "by_symbol": [],
        "repeated_wrong": [],
        "recent": [],
    }
    app.state.signal_outcome_review_service = outcome_service

    # Strategy cards & microscope
    card = SimpleNamespace(
        card_id="card-1",
        id="card-1",
        name="H01 Card",
        version="1.0.0",
        author="owner",
        created_at=NOW,
        release_id="strat-v1",
        summary_vi="Mô tả ngắn",
        layers=(),
        nodes=(),
        edges=(),
        rules=(),
        parameters=(),
        metrics=(),
        entry_rules=(),
        exit_rules=(),
        risk_rules=(),
        compatibility=SimpleNamespace(target_venues=(), target_symbols=(), timeframes=()),
        execution_profile=SimpleNamespace(
            assumed_taker_fee="0.0005",
            assumed_slippage_bps="5",
            model_dump=lambda **kw: {},
        ),
        model_dump=lambda **kw: {"card_id": "card-1", "name": "H01 Card"},
    )
    card_service = AsyncMock()
    card_service.list_cards.return_value = {
        "cards": [],
        "releases": [],
        "release_status": None,
        "release_id": None,
    }
    card_service.get_domain_card.return_value = card
    app.state.strategy_card_service = card_service

    microscope_service = SimpleNamespace(
        get_presets=lambda: [],
        inspect_bar=lambda **kwargs: None,
    )
    app.state.microscope_replay_service = microscope_service

    # Backtests
    backtest_service = AsyncMock()
    backtest_service.list.return_value = []
    app.state.backtest_replay_job_service = backtest_service

    # Learning model registry
    registry_facade = AsyncMock()
    registry_facade.count_entries.return_value = 0
    registry_facade.list_entries_page.return_value = []
    registry_facade.get_active_pointer.return_value = None
    registry_facade.list_events_for_entries.return_value = {}
    app.state.learning_model_registry_service = SimpleNamespace(
        for_principal=lambda p: registry_facade
    )

    app.include_router(web_router)
    app.include_router(backtest_replay_router)
    app.include_router(learning_model_registry_page_router)

    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE_BASE_NAME, "valid-session")
    return client


def test_export_reports_csv_parameter_matrix() -> None:
    """Kiểm tra xuất CSV cho workspace, bot đầy đủ filter, và lỗi 422 hợp lệ."""
    client = _build_client()
    params_ws = {
        "scope": "workspace",
        "bot_id": "",
        "start": "2026-12-01T00:00:00Z",
        "end": "2026-12-10T00:00:00Z",
        "symbol": "",
        "side": "",
        "timeframe": "",
        "strategy": "",
        "session_name": "",
        "weekday": "",
    }
    r_ws = client.get("/admin/reports/export.csv", params=params_ws)
    assert r_ws.status_code == 200
    assert "text/csv" in r_ws.headers["content-type"]

    r_bot = client.get(
        "/admin/reports/export.csv",
        params={
            "scope": "bot",
            "bot_id": str(BOT_ID),
            "start": "2026-12-01T00:00:00Z",
            "end": "2026-12-10T00:00:00Z",
            "symbol": "BTCUSDT",
            "side": "LONG",
            "timeframe": "1h",
            "strategy": "strat-v1",
            "session_name": "",
            "weekday": "0",
        },
    )
    assert r_bot.status_code == 200
    assert "BTCUSDT" in r_bot.text

    assert (
        client.get(
            "/admin/reports/export.csv",
            params={
                "scope": "bot",
                "bot_id": str(BOT_ID),
                "start": "2026-12-01T00:00:00Z",
                "end": "2026-12-10T00:00:00Z",
                "weekday": "9",
            },
        ).status_code
        == 422
    )


def test_all_admin_pages_accept_empty_and_full_filter_params() -> None:
    """Toàn bộ các trang Admin HTML không bị 422/500 khi nhận query rỗng hoặc đầy đủ filter."""
    client = _build_client()

    # 1. /admin/chart
    assert (
        client.get("/admin/chart", params={"bot_id": "", "symbol": "", "timeframe": ""}).status_code
        == 200
    )
    assert (
        client.get(
            "/admin/chart", params={"bot_id": str(BOT_ID), "symbol": "BTCUSDT", "timeframe": "1h"}
        ).status_code
        == 200
    )

    # 2. /admin/scanner
    assert (
        client.get(
            "/admin/scanner",
            params={"timeframe": "", "min_volume": "", "range_min": "", "range_max": ""},
        ).status_code
        == 200
    )
    assert (
        client.get(
            "/admin/scanner",
            params={"timeframe": "4h", "min_volume": "1000000"},
        ).status_code
        == 200
    )

    # 3. /admin/calendar
    assert client.get("/admin/calendar", params={"edit": "", "notice": ""}).status_code == 200
    assert (
        client.get(
            "/admin/calendar", params={"edit": str(EVENT_ID), "notice": "updated"}
        ).status_code
        == 200
    )
    assert client.get("/admin/calendar", params={"edit": "bad-uuid"}).status_code == 422

    # 4. /admin/ai-analyses
    assert client.get("/admin/ai-analyses", params={"topic": "", "valid": ""}).status_code == 200
    assert (
        client.get("/admin/ai-analyses", params={"topic": "macro", "valid": "yes"}).status_code
        == 200
    )

    # 5. /admin/signal-outcomes
    assert (
        client.get(
            "/admin/signal-outcomes",
            params={
                "bot": "",
                "release": "",
                "symbol": "",
                "timeframe": "",
                "horizon": "",
                "period": "",
            },
        ).status_code
        == 200
    )
    assert (
        client.get(
            "/admin/signal-outcomes",
            params={
                "bot": str(BOT_ID),
                "release": "strat-v1",
                "symbol": "BTCUSDT",
                "timeframe": "1h",
                "horizon": "12",
                "period": "7",
            },
        ).status_code
        == 200
    )
    assert client.get("/admin/signal-outcomes", params={"horizon": "abc"}).status_code == 422

    # 6. /admin/strategy-cards & microscope
    assert (
        client.get(
            "/admin/strategy-cards", params={"release_status": "", "release_id": ""}
        ).status_code
        == 200
    )
    assert (
        client.get(
            "/admin/strategy-cards/card-1/microscope",
            params={"bot_id": "", "symbol": "", "timeframe": "", "release_id": "", "bar_time": ""},
        ).status_code
        == 200
    )
    assert (
        client.get(
            "/admin/strategy-cards/card-1/microscope",
            params={
                "bot_id": str(BOT_ID),
                "symbol": "BTCUSDT",
                "timeframe": "1h",
                "release_id": "strat-v1",
                "bar_time": "1700000000",
            },
        ).status_code
        == 200
    )
    assert (
        client.get(
            "/admin/strategy-cards/card-1/microscope", params={"bar_time": "abc"}
        ).status_code
        == 422
    )

    # 7. /admin/backtests
    assert (
        client.get(
            "/admin/backtests", params={"error": "", "submitted": "", "bundle_hash": ""}
        ).status_code
        == 200
    )
    assert (
        client.get("/admin/backtests", params={"error": "invalid", "submitted": "true"}).status_code
        == 200
    )

    # 8. /admin/learning/models
    assert client.get("/admin/learning/models", params={"artifact_id": ""}).status_code == 200
    assert (
        client.get("/admin/learning/models", params={"artifact_id": str(ARTIFACT_ID)}).status_code
        == 200
    )
    assert (
        client.get("/admin/learning/models", params={"artifact_id": "not-uuid"}).status_code == 422
    )
