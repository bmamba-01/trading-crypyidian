"""Unit tests cho bộ feature chuẩn hóa bất biến theo quy mô giá (AI-5 / CRY-236)."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from trading_bot.domain.learning.normalized_features import (
    SCALE_INVARIANT_FEATURE_NAMES,
    extract_scale_invariant_features_from_bars,
    scale_invariant_schema_hash,
)
from trading_bot.domain.market.features import atr_pct
from trading_bot.domain.market.models import OHLCVBar


def _synthetic_bars(*, scale: float = 1.0, count: int = 60) -> list[OHLCVBar]:
    start = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    bars: list[OHLCVBar] = []
    price = 60000.0 * scale
    for idx in range(count):
        open_t = start + timedelta(hours=idx)
        close_t = open_t + timedelta(hours=1)
        drift = 1.0 + (0.004 if idx % 3 != 0 else -0.002)
        o = price
        c = price * drift
        h = max(o, c) * 1.005
        lo = min(o, c) * 0.995
        vol = 100.0 + (idx % 7) * 15.0
        bars.append(
            OHLCVBar(
                symbol="BTCUSDT" if scale == 1.0 else "PUMPUSDT",
                timeframe="1h",
                open_time=open_t,
                close_time=close_t,
                event_at=close_t,
                received_at=close_t,
                available_at=close_t,
                is_closed=True,
                open=Decimal(f"{o:.10f}"),
                high=Decimal(f"{h:.10f}"),
                low=Decimal(f"{lo:.10f}"),
                close=Decimal(f"{c:.10f}"),
                volume=Decimal(f"{vol:.4f}"),
            )
        )
        price = c
    return bars


def test_atr_pct_is_scale_invariant() -> None:
    """atr_pct(high, low, close) không đổi khi nhân toàn bộ giá với hệ số dương."""
    bars_hi = _synthetic_bars(scale=1.0, count=30)
    bars_lo = _synthetic_bars(scale=0.0001, count=30)
    s_hi = atr_pct(
        [float(b.high) for b in bars_hi],
        [float(b.low) for b in bars_hi],
        [float(b.close) for b in bars_hi],
        14,
    )
    s_lo = atr_pct(
        [float(b.high) for b in bars_lo],
        [float(b.low) for b in bars_lo],
        [float(b.close) for b in bars_lo],
        14,
    )
    assert s_hi[-1] is not None
    assert s_lo[-1] is not None
    assert math.isclose(s_hi[-1], s_lo[-1], rel_tol=1e-9, abs_tol=1e-12)


def test_scale_invariant_feature_vector_parity_across_price_scales_and_no_lookahead() -> None:
    """BTC ($60k) và coin nhỏ ($6) cùng hành vi giá cho vector giống hệt nhau, chống lookahead."""
    bars_btc = _synthetic_bars(scale=1.0, count=65)
    bars_micro = _synthetic_bars(scale=0.0001, count=65)
    cutoff = bars_btc[55].available_at

    vec_btc = extract_scale_invariant_features_from_bars(
        bars_btc, decision_time=cutoff, estimated_cost_r=0.08
    )
    vec_micro = extract_scale_invariant_features_from_bars(
        bars_micro, decision_time=cutoff, estimated_cost_r=0.08
    )
    assert tuple(name for name, _ in vec_btc.features) == SCALE_INVARIANT_FEATURE_NAMES
    assert vec_btc.schema_hash == scale_invariant_schema_hash()
    for (n1, v1), (n2, v2) in zip(vec_btc.features, vec_micro.features, strict=True):
        assert n1 == n2
        assert math.isclose(v1, v2, rel_tol=1e-8, abs_tol=1e-10)

    # Thêm 10 nến tương lai (available_at > cutoff) không làm đổi vector (chống lookahead)
    vec_cut = extract_scale_invariant_features_from_bars(
        bars_btc[:56], decision_time=cutoff, estimated_cost_r=0.08
    )
    assert vec_cut.values_hash == vec_btc.values_hash


def test_scale_invariant_features_fail_closed_on_short_history_or_bad_cost() -> None:
    """Thiếu warmup hoặc estimated_cost_r âm phải bị từ chối fail-closed."""
    short_bars = _synthetic_bars(scale=1.0, count=20)
    with pytest.raises(ValueError, match="tối thiểu"):
        extract_scale_invariant_features_from_bars(
            short_bars, decision_time=short_bars[-1].available_at
        )
    full_bars = _synthetic_bars(scale=1.0, count=50)
    with pytest.raises(ValueError, match="estimated_cost_r"):
        extract_scale_invariant_features_from_bars(
            full_bars, decision_time=full_bars[-1].available_at, estimated_cost_r=-0.1
        )
