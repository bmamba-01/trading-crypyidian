"""Unit test cho IND-6 (CRY-74): lớp hiển thị tùy chọn Supertrend & Ichimoku trên /admin/chart."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from trading_bot.application.market_chart import build_market_chart_payload
from trading_bot.application.strategy_market_requirements import FEATURES_BY_RELEASE
from trading_bot.domain.market.chart_overlays import (
    IND6_DISPLAY_FORMULA_VERSION,
    ichimoku_overlay,
    supertrend_overlay,
)


def _make_bars(count: int, *, step: float = 1.0, reverse_at: int | None = None) -> list[dict]:
    start = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    bars: list[dict] = []
    price = 100.0
    for idx in range(count):
        delta = -step * 2.5 if (reverse_at is not None and idx >= reverse_at) else step
        open_p = price
        close_p = max(10.0, price + delta)
        high_p = max(open_p, close_p) + 0.8
        low_p = min(open_p, close_p) - 0.8
        bars.append(
            {
                "time": int((start + timedelta(minutes=5 * idx)).timestamp()),
                "open": open_p,
                "high": high_p,
                "low": low_p,
                "close": close_p,
                "volume": 1000.0 + idx * 10.0,
                "taker_buy_volume": 550.0,
                "source": "binance_usdm_rest",
            }
        )
        price = close_p
    return bars


def test_supertrend_overlay_flips_direction_and_never_overlaps() -> None:
    bars = _make_bars(60, step=1.5, reverse_at=35)
    highs = [b["high"] for b in bars]
    lows = [b["low"] for b in bars]
    closes = [b["close"] for b in bars]

    up, down = supertrend_overlay(highs, lows, closes, period=10, multiplier=3.0)
    assert len(up) == len(bars)
    assert len(down) == len(bars)

    for u, d in zip(up, down, strict=True):
        assert not (u is not None and d is not None)

    assert any(u is not None for u in up[:35])
    assert any(d is not None for d in down[36:])


def test_supertrend_overlay_short_series_returns_all_none() -> None:
    up, down = supertrend_overlay([101.0, 102.0], [99.0, 100.0], [100.0, 101.0], period=10)
    assert up == [None, None]
    assert down == [None, None]


def test_ichimoku_overlay_shifts_senkou_forward_and_chikou_backward() -> None:
    bars = _make_bars(80, step=0.5)
    times = [b["time"] for b in bars]
    highs = [b["high"] for b in bars]
    lows = [b["low"] for b in bars]
    closes = [b["close"] for b in bars]

    ichi = ichimoku_overlay(times, highs, lows, closes, interval_seconds=300)
    assert len(ichi["tenkan"]) == len(bars) - 8
    assert len(ichi["kijun"]) == len(bars) - 25
    assert len(ichi["senkou_a"]) == len(bars) - 25
    assert len(ichi["senkou_b"]) == len(bars) - 51
    assert len(ichi["chikou"]) == len(bars) - 26

    # Senkou Span A/B dịch tiến +26 nến vượt qua times[-1]
    assert ichi["senkou_a"][-1]["time"] == times[-1] + 26 * 300
    assert ichi["senkou_b"][-1]["time"] == times[-1] + 26 * 300

    # Chikou Span vẽ giá đóng cửa hiện tại lùi 26 nến (bắt đầu tại times[0] = closes[26])
    assert ichi["chikou"][0] == {"time": times[0], "value": closes[26]}
    assert ichi["chikou"][-1] == {"time": times[-27], "value": closes[-1]}


def test_market_chart_payload_includes_ind6_overlays_and_version() -> None:
    bars = _make_bars(80, step=0.8, reverse_at=50)
    payload = build_market_chart_payload(symbol="BTCUSDT", timeframe="5m", bars=bars)

    assert payload["formula_versions"]["ind6_display"] == IND6_DISPLAY_FORMULA_VERSION
    lines = payload["lines"]
    for key in (
        "supertrend_up",
        "supertrend_down",
        "ichimoku_tenkan",
        "ichimoku_kijun",
        "ichimoku_senkou_a",
        "ichimoku_senkou_b",
        "ichimoku_chikou",
    ):
        assert key in lines
        assert isinstance(lines[key], list)
        assert len(lines[key]) > 0


def test_ind6_overlays_are_display_only_not_in_strategy_rules() -> None:
    for release_id, by_tf in FEATURES_BY_RELEASE.items():
        all_feats = [feat for feats in by_tf.values() for feat in feats]
        joined = " ".join(all_feats).lower()
        assert "supertrend" not in joined, f"{release_id} không được chứa supertrend"
        assert "ichimoku" not in joined, f"{release_id} không được chứa ichimoku"
        assert "chikou" not in joined, f"{release_id} không được chứa chikou"


def test_market_chart_template_has_default_off_toggles_and_vi_legend() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    template = (repo_root / "src/trading_bot/templates/admin/market_chart.html").read_text(
        encoding="utf-8"
    )
    assert '("supertrend", "Supertrend (10, 3)", false)' in template
    assert '("ichimoku", "Ichimoku Cloud (9/26/52)", false)' in template
    assert "Chikou" in template
    assert "không dùng làm tín hiệu" in template or "không đưa vào rule" in template
    assert "IND-6" in template or "chỉ hiển thị" in template


@pytest.mark.parametrize("bad_period", [0, -1])
def test_supertrend_rejects_non_positive_period(bad_period: int) -> None:
    with pytest.raises(ValueError, match="period"):
        supertrend_overlay([10.0], [9.0], [9.5], period=bad_period)
