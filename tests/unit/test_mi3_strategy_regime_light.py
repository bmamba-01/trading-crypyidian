"""Unit tests cho MI-3 (CRY-77): đèn chế độ thị trường theo chiến lược và thời gian ở trạng thái."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from trading_bot.domain.market.strategy_regime_light import (
    RegimeLightColor,
    evaluate_strategy_regime_light,
)


def _bars_trending(
    count: int = 120, *, start_price: float = 100.0, step: float = 0.8
) -> list[dict[str, Any]]:
    t0 = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    out: list[dict[str, Any]] = []
    for i in range(count):
        c = round(start_price + i * step, 4)
        o = round(c - 0.3, 4)
        h = round(c + 0.5, 4)
        low_v = round(o - 0.4, 4)
        open_t = t0 + timedelta(hours=i)
        close_t = open_t + timedelta(hours=1)
        out.append(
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
    return out


def _bars_ranging(count: int = 120, *, center: float = 100.0) -> list[dict[str, Any]]:
    t0 = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    out: list[dict[str, Any]] = []
    for i in range(count):
        offset = 0.25 if i % 2 == 0 else -0.25
        c = round(center + offset, 4)
        o = round(center - offset * 0.5, 4)
        h = round(max(o, c) + 0.15, 4)
        low_v = round(min(o, c) - 0.15, 4)
        open_t = t0 + timedelta(hours=i)
        close_t = open_t + timedelta(hours=1)
        out.append(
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
    return out


def test_h01_trend_strategy_is_green_in_strong_uptrend() -> None:
    bars = _bars_trending(120, step=0.9)
    res = evaluate_strategy_regime_light(bars, strategy_id="h01-v1")
    assert res.color is RegimeLightColor.GREEN
    assert res.label_vi == "Thuận lợi"
    assert res.satisfied_count == res.total_conditions
    assert res.duration_bars >= 1
    assert res.duration_seconds >= 3600
    assert "không phải dự báo" in res.note_vi.lower()


def test_h06_range_strategy_is_green_in_chop_and_red_in_trend() -> None:
    range_bars = _bars_ranging(120)
    res_range = evaluate_strategy_regime_light(range_bars, strategy_id="h06-v1")
    assert res_range.color is RegimeLightColor.GREEN
    assert res_range.satisfied_count == res_range.total_conditions

    trend_bars = _bars_trending(120, step=0.9)
    res_trend = evaluate_strategy_regime_light(trend_bars, strategy_id="h06-v1")
    assert res_trend.color is RegimeLightColor.RED
    assert res_trend.label_vi == "Không thuận lợi"


def test_insufficient_bars_fails_closed_to_red() -> None:
    bars = _bars_trending(10)
    res = evaluate_strategy_regime_light(bars, strategy_id="h03-v3-15m")
    assert res.color is RegimeLightColor.RED
    assert res.duration_bars == 0
    assert res.state_since is None


def test_duration_tracks_state_transition() -> None:
    # 70 nến đi ngang rồi chuyển sang 50 nến tăng mạnh -> duration phải đếm từ lúc chuyển xanh
    chop = _bars_ranging(70)
    t_last = chop[-1]["open_time"]
    combined = list(chop)
    for i in range(1, 51):
        c = round(100.0 + i * 1.2, 4)
        o = round(c - 0.3, 4)
        h = round(c + 0.5, 4)
        low_v = round(o - 0.4, 4)
        open_t = t_last + timedelta(hours=i)
        close_t = open_t + timedelta(hours=1)
        combined.append(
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
    res = evaluate_strategy_regime_light(combined, strategy_id="h01-v1")
    assert res.color is RegimeLightColor.GREEN
    assert 1 <= res.duration_bars < len(combined)
    assert res.state_since is not None
