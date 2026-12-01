"""Unit tests tích hợp MI-3 (CRY-77) và MI-4 (CRY-78) qua BotReportingService & Admin API."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from trading_bot.app import create_app
from trading_bot.application.bot_reporting import BotReportingService
from trading_bot.auth.policy import Principal, Role
from trading_bot.auth.router import current_identity
from trading_bot.auth.service import AuthIdentity


def _sample_bars(count: int = 120) -> list[dict[str, object]]:
    t0 = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    bars: list[dict[str, object]] = []
    for i in range(count):
        c = round(100.0 + i * 0.7, 4)
        o = round(c - 0.3, 4)
        h = round(c + 0.4, 4)
        low_v = round(o - 0.3, 4)
        open_t = t0 + timedelta(hours=i)
        close_t = open_t + timedelta(hours=1)
        bars.append(
            {
                "open_time": open_t,
                "close_time": close_t,
                "open": o,
                "high": h,
                "low": low_v,
                "close": c,
                "volume": 1000.0,
            }
        )
    return bars


@pytest.mark.asyncio
async def test_bot_reporting_get_strategy_diagnostics() -> None:
    svc = BotReportingService.__new__(BotReportingService)
    bars = _sample_bars(120)
    svc.get_market_bars = AsyncMock(return_value=bars)  # type: ignore[method-assign]
    svc.get_bot_detail = AsyncMock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(strategy_release_id="h01-v1")
    )

    principal = Principal(
        user_id=uuid4(),
        membership_id=uuid4(),
        workspace_id=uuid4(),
        roles=frozenset({Role.OWNER}),
        mfa_verified_at=datetime.now(UTC),
    )
    result = await svc.get_strategy_diagnostics(
        principal,
        bot_id=uuid4(),
        symbol="BTCUSDT",
        timeframe="15m",
    )
    assert result["strategy_id"] == "h01-v1"
    assert result["regime_light"]["color"] in {"GREEN", "YELLOW", "RED"}
    assert result["regime_light"]["duration_bars"] >= 1
    assert result["ood_assessment"]["status"] in {
        "IN_DISTRIBUTION",
        "NEAR_BOUNDARY",
        "OUT_OF_DISTRIBUTION",
    }
    assert result["ood_assessment"]["reference_sample_count"] >= 30


def test_admin_strategy_diagnostics_endpoint() -> None:
    ws = uuid4()
    bot_id = uuid4()
    principal = Principal(
        user_id=uuid4(),
        membership_id=uuid4(),
        workspace_id=ws,
        roles=frozenset({Role.OWNER}),
        mfa_verified_at=datetime.now(UTC),
    )
    identity = AuthIdentity(
        principal=principal,
        email="owner@crypidian.local",
    )
    app = create_app()

    app.dependency_overrides[current_identity] = lambda: identity
    fake_reporting = SimpleNamespace(
        get_strategy_diagnostics=AsyncMock(
            return_value={
                "symbol": "BTCUSDT",
                "timeframe": "15m",
                "strategy_id": "h03-v3-15m",
                "regime_light": {
                    "color": "GREEN",
                    "label_vi": "Thuận lợi",
                    "strategy_id": "h03-v3-15m",
                    "family_label_vi": "Xu hướng / Phá vỡ",
                    "duration_text_vi": "2 giờ (8 nến)",
                    "satisfied_count": 2,
                    "total_conditions": 2,
                },
                "ood_assessment": {
                    "status": "IN_DISTRIBUTION",
                    "status_label_vi": "Trong vùng kiểm thử",
                    "is_ood": False,
                    "summary_vi": "Bình thường",
                    "metrics": [],
                },
            }
        )
    )
    app.state.bot_reporting_service = fake_reporting
    client = TestClient(app)
    resp = client.get(
        f"/admin/api/chart/strategy-diagnostics?bot_id={bot_id}&symbol=BTCUSDT&timeframe=15m"
    )
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    body = resp.json()
    assert body["status"] == "ok"
    assert body["regime_light"]["color"] == "GREEN"
    assert body["ood_assessment"]["status"] == "IN_DISTRIBUTION"
