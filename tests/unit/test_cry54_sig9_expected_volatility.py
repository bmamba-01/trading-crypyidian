"""Unit test cho CRY-54 (SIG-9): dải biến động dự kiến 4 giờ (bootstrap theo chế độ)."""

from __future__ import annotations

from datetime import UTC, datetime

from trading_bot.application.market_chart import build_market_chart_payload
from trading_bot.domain.strategy.expected_volatility import (
    SIG9_VOLATILITY_VERSION,
    compute_expected_volatility_band,
)


def _sample_bars(count: int = 80, interval_seconds: int = 3600) -> list[dict[str, object]]:
    base_ts = int(datetime(2026, 12, 1, 0, 0, tzinfo=UTC).timestamp())
    bars: list[dict[str, object]] = []
    price = 100.0
    for idx in range(count):
        # Dao động có chu kỳ biến động thấp rồi cao để kiểm tra phân loại chế độ.
        step = 0.002 if idx < 40 else (0.015 if idx % 2 == 0 else -0.012)
        prev = price
        price = round(prev * (1.0 + step), 4)
        bars.append(
            {
                "time": base_ts + idx * interval_seconds,
                "open": prev,
                "high": max(prev, price) * 1.003,
                "low": min(prev, price) * 0.997,
                "close": price,
                "volume": 100.0 + idx,
                "source": "BINANCE_USDM_REST_BACKFILL",
            }
        )
    return bars


def test_sig9_expected_volatility_deterministic_and_non_directional() -> None:
    closes = [float(bar["close"]) for bar in _sample_bars(80)]
    first = compute_expected_volatility_band(closes=closes, interval_seconds=3600)
    second = compute_expected_volatility_band(closes=closes, interval_seconds=3600)

    assert first == second
    assert first["version"] == SIG9_VOLATILITY_VERSION
    assert first["status"] == "OK"
    assert first["used_in_entry_rules"] is False
    assert first["is_directional_forecast"] is False
    assert "KHÔNG phải dự báo hướng" in first["disclaimer"]
    assert "KHÔNG dùng làm điều kiện vào lệnh" in first["disclaimer"]
    assert first["steps"] == 4
    assert first["band_80_low"] <= first["band_50_low"] <= first["band_50_high"]
    assert first["band_50_high"] <= first["band_80_high"]
    assert first["expected_move_pct"] > 0


def test_sig9_fails_closed_when_insufficient_data_or_wide_timeframe() -> None:
    insufficient = compute_expected_volatility_band(
        closes=[100.0 + i for i in range(10)],
        interval_seconds=3600,
    )
    assert insufficient["status"] == "INSUFFICIENT_DATA"
    assert insufficient["used_in_entry_rules"] is False

    wide = compute_expected_volatility_band(
        closes=[100.0 + i for i in range(60)],
        interval_seconds=86400,
    )
    assert wide["status"] == "TIMEFRAME_TOO_WIDE"
    assert wide["used_in_entry_rules"] is False


def test_market_chart_payload_includes_sig9_expected_volatility() -> None:
    bars = _sample_bars(80, interval_seconds=3600)
    payload = build_market_chart_payload(
        symbol="BTCUSDT",
        timeframe="1h",
        bars=bars,
    )
    assert payload["formula_versions"]["expected_volatility"] == SIG9_VOLATILITY_VERSION
    ev = payload["expected_volatility"]
    assert ev["status"] == "OK"
    assert ev["used_in_entry_rules"] is False
    assert ev["regime"] in {"LOW_VOL", "NORMAL_VOL", "HIGH_VOL", "ALL_HISTORY"}
