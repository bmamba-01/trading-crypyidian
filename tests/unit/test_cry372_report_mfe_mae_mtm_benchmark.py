"""Unit test cho CRY-372 (WP-07D): MFE/MAE theo nến, đường vốn MTM và benchmark."""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

from fastapi.testclient import TestClient

from trading_bot.admin.web_router import REPORT_CSV_FIELDS
from trading_bot.app import create_app
from trading_bot.auth.policy import Principal, Role
from trading_bot.auth.router import current_identity
from trading_bot.auth.service import AuthIdentity
from trading_bot.config.settings import AppSettings
from trading_bot.domain.portfolio.report_excursion_mtm import (
    ClosedBarPoint,
    build_report_mfe_mae_mtm_benchmark,
    compute_benchmark,
    compute_trade_excursion,
)


def _bar(
    symbol: str,
    ts: datetime,
    *,
    high: str,
    low: str,
    close: str,
    available_at: datetime | None = None,
    timeframe: str = "1h",
) -> ClosedBarPoint:
    close_ts = ts + timedelta(hours=1)
    return ClosedBarPoint(
        symbol=symbol,
        timeframe=timeframe,
        open_time=ts,
        close_time=close_ts,
        available_at=available_at or close_ts,
        high=Decimal(high),
        low=Decimal(low),
        close=Decimal(close),
    )


def test_trade_excursion_long_and_short_deterministic_no_lookahead() -> None:
    t0 = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    long_trade = {
        "trade_id": "t-long",
        "symbol": "BTCUSDT",
        "side": "LONG",
        "opened_at": t0.isoformat(),
        "closed_at": (t0 + timedelta(hours=2)).isoformat(),
        "fills": [
            {"role": "ENTRY", "price": "100", "quantity": "1"},
            {"role": "EXIT", "price": "104", "quantity": "1"},
        ],
        "net_pnl": "4",
    }
    short_trade = {
        "trade_id": "t-short",
        "symbol": "ETHUSDT",
        "side": "SHORT",
        "opened_at": t0.isoformat(),
        "closed_at": (t0 + timedelta(hours=2)).isoformat(),
        "fills": [
            {"role": "ENTRY", "price": "200", "quantity": "1"},
            {"role": "EXIT", "price": "190", "quantity": "1"},
        ],
        "net_pnl": "10",
    }
    bars = [
        _bar("BTCUSDT", t0, high="106", low="98", close="102"),
        _bar("BTCUSDT", t0 + timedelta(hours=1), high="108", low="99", close="104"),
        # Nến có available_at sau closed_at phải bị loại (không lookahead).
        _bar(
            "BTCUSDT",
            t0 + timedelta(hours=1),
            high="150",
            low="50",
            close="140",
            available_at=t0 + timedelta(hours=3),
        ),
        _bar("ETHUSDT", t0, high="210", low="180", close="195"),
        _bar("ETHUSDT", t0 + timedelta(hours=1), high="204", low="186", close="190"),
    ]

    ex_long = compute_trade_excursion(long_trade, bars)
    assert ex_long["status"] == "OK"
    assert ex_long["mfe_pct"] == "8.0000"
    assert ex_long["mae_pct"] == "2.0000"
    assert ex_long["bar_count"] == 2

    ex_short = compute_trade_excursion(short_trade, bars)
    assert ex_short["status"] == "OK"
    assert ex_short["mfe_pct"] == "10.0000"
    assert ex_short["mae_pct"] == "5.0000"
    assert ex_short["bar_count"] == 2


def test_excursion_mtm_and_benchmark_insufficient_data_fail_closed() -> None:
    t0 = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    trade = {
        "trade_id": "t-1",
        "symbol": "BTCUSDT",
        "side": "LONG",
        "opened_at": t0.isoformat(),
        "closed_at": (t0 + timedelta(hours=1)).isoformat(),
        "fills": [{"role": "ENTRY", "price": "100", "quantity": "1"}],
        "net_pnl": "5",
    }
    bundle = build_report_mfe_mae_mtm_benchmark(
        trades=[trade],
        bars=[],
        initial_capital=None,
    )
    assert bundle["trade_excursions"]["t-1"]["status"] == "INSUFFICIENT_DATA"
    assert bundle["trade_excursions"]["t-1"]["mfe_pct"] is None
    assert bundle["trade_excursions"]["t-1"]["label"] == "Chưa đủ dữ liệu"
    assert bundle["excursion_summary"]["status"] == "INSUFFICIENT_DATA"
    assert bundle["mtm_equity"]["status"] == "INSUFFICIENT_DATA"
    assert bundle["benchmark"]["status"] == "INSUFFICIENT_DATA"

    # 1 nến benchmark cũng không đủ (< 2 nến).
    bm_one = compute_benchmark(
        bars=[_bar("BTCUSDT", t0, high="105", low="99", close="100")],
        symbol="BTCUSDT",
    )
    assert bm_one["status"] == "INSUFFICIENT_DATA"


def test_mtm_equity_and_benchmark_with_unrealized_drawdown() -> None:
    t0 = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    trades = [
        {
            "trade_id": "t-1",
            "symbol": "BTCUSDT",
            "side": "LONG",
            "opened_at": t0.isoformat(),
            "closed_at": (t0 + timedelta(hours=3)).isoformat(),
            "fills": [{"role": "ENTRY", "price": "100", "quantity": "10"}],
            "net_pnl": "100",
        }
    ]
    bars = [
        # Đang mở: giá giảm xuống 90 -> unrealized -100 -> equity 900 (DD 10%).
        _bar("BTCUSDT", t0, high="102", low="88", close="90"),
        # Đang mở: giá lên 105 -> unrealized +50 -> equity 1050.
        _bar("BTCUSDT", t0 + timedelta(hours=1), high="106", low="90", close="105"),
        # Đã đóng ở t0+3h: realized +100 -> equity 1100.
        _bar("BTCUSDT", t0 + timedelta(hours=2), high="112", low="104", close="110"),
    ]
    bundle = build_report_mfe_mae_mtm_benchmark(
        trades=trades,
        bars=bars,
        initial_capital=Decimal("1000"),
        benchmark_symbol="BTCUSDT",
    )
    mtm = bundle["mtm_equity"]
    assert mtm["status"] == "OK"
    assert mtm["initial_capital"] == "1000.0000"
    assert mtm["ending_equity"] == "1100.0000"
    assert mtm["return_pct"] == "10.0000"
    assert mtm["max_drawdown_pct"] == "10.0000"
    assert mtm["bar_count"] == 3

    bm = bundle["benchmark"]
    assert bm["status"] == "OK"
    assert bm["symbol"] == "BTCUSDT"
    assert bm["start_price"] == "90"
    assert bm["end_price"] == "110"
    assert bm["excess_return_pct"] is not None


def test_admin_reports_page_and_csv_render_mfe_mae_mtm_benchmark() -> None:
    ws_id = uuid4()
    bot_id = uuid4()
    t0 = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    principal = Principal(
        user_id=uuid4(),
        membership_id=uuid4(),
        workspace_id=ws_id,
        roles=frozenset({Role.OWNER}),
        mfa_verified_at=datetime.now(UTC),
    )

    sample_trade = {
        "trade_id": str(uuid4()),
        "bot_id": str(bot_id),
        "symbol": "BTCUSDT",
        "side": "LONG",
        "quote_asset": "USDT",
        "status": "CLOSED",
        "opened_at": t0.isoformat(),
        "closed_at": (t0 + timedelta(hours=2)).isoformat(),
        "fills": [
            {"role": "ENTRY", "price": "100", "quantity": "2"},
            {"role": "EXIT", "price": "105", "quantity": "2"},
        ],
        "gross_pnl": "10",
        "fee_total": "0.5",
        "funding_total": "0",
        "slippage_total": "0",
        "total_cost": "0.5",
        "net_pnl": "9.5",
        "entry_reason": "SIGNAL_BREAKOUT",
        "exit_reason": "TAKE_PROFIT",
    }

    class _FakeReportService:
        async def list_bots(self, _principal: Principal) -> list[dict[str, Any]]:
            return [
                {
                    "bot_id": str(bot_id),
                    "id": str(bot_id),
                    "name": "Bot Test CRY-372",
                    "status": "ENABLED",
                    "mode": "PAPER",
                    "account": {"account_id": str(uuid4()), "status": "ENABLED", "mode": "PAPER"},
                }
            ]

        async def get_bot_report(self, _query: Any, _principal: Principal) -> Any:
            return SimpleNamespace(
                as_dict=lambda: {
                    "report_version": "bot-report.v2",
                    "scope": "bot",
                    "bot_id": str(bot_id),
                    "report_hash": "abc123",
                    "totals_by_quote_asset": {
                        "USDT": {
                            "closed_trades": 1,
                            "open_trades": 0,
                            "gross_pnl": "10",
                            "total_cost": "0.5",
                            "net_pnl": "9.5",
                        }
                    },
                    "trades": [dict(sample_trade)],
                    "open_trades": [],
                }
            )

        async def get_trade_plan_summaries(self, *_args: Any, **_kwargs: Any) -> dict[UUID, Any]:
            return {}

        async def get_report_mfe_mae_mtm_benchmark(
            self,
            _query: Any,
            _principal: Principal,
            *,
            trades: list[dict[str, Any]],
            benchmark_symbol: str = "BTCUSDT",
        ) -> dict[str, Any]:
            bars = [
                _bar("BTCUSDT", t0, high="108", low="97", close="102"),
                _bar("BTCUSDT", t0 + timedelta(hours=1), high="106", low="99", close="105"),
            ]
            return build_report_mfe_mae_mtm_benchmark(
                trades=trades,
                bars=bars,
                initial_capital=Decimal("1000"),
                benchmark_symbol=benchmark_symbol,
            )

    app = create_app(AppSettings(app_env="test", process_role="admin-web"))
    fake_service = _FakeReportService()
    app.state.bot_admin_service = fake_service
    app.state.bot_reporting_service = fake_service
    app.dependency_overrides[current_identity] = lambda: AuthIdentity(
        principal=principal, email="owner@crypidian.local"
    )
    client = TestClient(app)

    params = {
        "scope": "bot",
        "bot_id": str(bot_id),
        "start": t0.isoformat(),
        "end": (t0 + timedelta(hours=3)).isoformat(),
    }
    html_resp = client.get("/admin/reports", params=params)
    assert html_resp.status_code == 200
    assert "report-mtm-benchmark" in html_resp.text
    assert "MFE / MAE" in html_resp.text
    assert "+8" in html_resp.text
    assert "-3" in html_resp.text

    csv_resp = client.get("/admin/reports/export.csv", params=params)
    assert csv_resp.status_code == 200
    rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
    assert len(rows) == 1
    assert list(rows[0]) == list(REPORT_CSV_FIELDS)
    assert rows[0]["mfe_pct"] == "8.0000"
    assert rows[0]["mae_pct"] == "3.0000"
