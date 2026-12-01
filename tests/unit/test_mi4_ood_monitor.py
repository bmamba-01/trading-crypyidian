"""Unit tests cho MI-4 (CRY-78): cảnh báo 'ngoài vùng đã kiểm thử' (OOD theo phân vị)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from trading_bot.domain.market.ood_monitor import (
    OodStatus,
    assess_ood_against_reference,
    build_ood_reference_from_bars,
)


def _make_bars(
    count: int,
    *,
    spread: float = 0.5,
    step: float = 0.05,
    spike_last_bars: int = 0,
    spike_spread: float = 12.0,
) -> list[dict[str, Any]]:
    t0 = datetime(2026, 10, 1, 0, 0, tzinfo=UTC)
    bars: list[dict[str, Any]] = []
    price = 100.0
    for i in range(count):
        sp = spike_spread if (spike_last_bars and i >= count - spike_last_bars) else spread
        price = price + (step if i % 2 == 0 else -step * 0.5)
        o = round(price, 4)
        c = round(price + sp * 0.4, 4)
        h = round(max(o, c) + sp, 4)
        low_v = round(min(o, c) - sp, 4)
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


def test_ood_detects_extreme_volatility_percentile() -> None:
    ref_bars = _make_bars(160, spread=0.4, step=0.05)
    ref = build_ood_reference_from_bars(
        ref_bars,
        funding_rates=[0.0001] * 80 + [0.0002] * 40,
        window_label="BT-1 180 ngày",
    )
    live_bars = _make_bars(60, spread=0.4, step=0.05, spike_last_bars=15, spike_spread=15.0)
    res = assess_ood_against_reference(
        live_bars,
        reference=ref,
        current_funding_rate=0.00015,
    )
    assert res.status is OodStatus.OUT_OF_DISTRIBUTION
    assert res.is_ood is True
    assert any(
        "phân vị" in w.lower() and "không còn đại diện" in w.lower() for w in res.warnings_vi
    )
    atr_metric = next(m for m in res.metrics if m.metric == "atr_pct")
    assert atr_metric.percentile >= 95.0


def test_ood_normal_when_within_reference_distribution() -> None:
    ref_bars = _make_bars(160, spread=0.5, step=0.1)
    ref = build_ood_reference_from_bars(
        ref_bars,
        funding_rates=[0.0001 + (i % 5) * 0.00005 for i in range(60)],
    )
    live_bars = _make_bars(60, spread=0.5, step=0.1)
    res = assess_ood_against_reference(
        live_bars,
        reference=ref,
        current_funding_rate=0.00015,
    )
    assert res.status is OodStatus.IN_DISTRIBUTION
    assert res.is_ood is False
    assert res.warnings_vi == ()


def test_ood_insufficient_reference_fails_closed() -> None:
    ref_bars = _make_bars(15, spread=0.5)
    ref = build_ood_reference_from_bars(ref_bars)
    live_bars = _make_bars(60, spread=0.5)
    res = assess_ood_against_reference(live_bars, reference=ref, min_samples=30)
    assert res.status is OodStatus.INSUFFICIENT_REFERENCE
    assert res.is_ood is False


def test_ood_detects_extreme_funding_rate() -> None:
    ref_bars = _make_bars(140, spread=0.5, step=0.05)
    ref = build_ood_reference_from_bars(
        ref_bars,
        funding_rates=[0.00005 + (i % 10) * 0.00001 for i in range(60)],
    )
    live_bars = _make_bars(60, spread=0.5, step=0.05)
    res = assess_ood_against_reference(
        live_bars,
        reference=ref,
        current_funding_rate=0.005,
    )
    assert res.status is OodStatus.OUT_OF_DISTRIBUTION
    assert res.is_ood is True
    funding_metric = next(m for m in res.metrics if m.metric == "funding_abs")
    assert funding_metric.percentile >= 95.0
