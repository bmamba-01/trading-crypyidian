"""Hợp đồng đặc trưng microstructure point-in-time cho H10, H12, H13 và H14 (WP-07B).

Module thuần (không I/O), tuân thủ chặt bất biến không nhìn trước tương lai:
mọi quan sát đều bị lọc ``available_at <= as_of`` (hoặc ``received_at <= as_of``) và
dữ liệu thiếu / bucket cắt / mất sequence đều fail-closed về ``MISSING`` hoặc ``None``.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from trading_bot.domain.market.models import OHLCVBar
from trading_bot.domain.market.stream_events import AggTradeEvent
from trading_bot.domain.market.trade_flow import TradeFlowBucket
from trading_bot.domain.strategy.contracts import FeatureObservation, FeatureQuality
from trading_bot.ports.market_data import FundingRateObservation, OpenInterestObservation

FEATURE_H10_FUNDING_ZSCORE = "h10_funding_zscore"
FEATURE_H10_OI_DELTA_ZSCORE = "h10_oi_delta_zscore"
FEATURE_H12_OI_GROWTH = "h12_oi_growth"
FEATURE_H12_TAKER_IMBALANCE = "h12_taker_imbalance"
FEATURE_H13_CVD_SESSION = "h13_cvd_session"
FEATURE_H13_CVD_LAG20 = "h13_cvd_lag20"
FEATURE_H13_SESSION_BAR_COUNT = "h13_session_bar_count"

_DEFAULT_SETTLEMENT_HOURS = 8.0
_ZERO = Decimal("0")
_TWO = Decimal("2")


def _require_aware(ts: datetime, name: str) -> datetime:
    if ts.tzinfo is None or ts.utcoffset() is None:
        raise ValueError(f"{name} phải có múi giờ.")
    return ts.astimezone(UTC)


def _zscore_latest(values: Sequence[float], *, min_samples: int) -> float | None:
    if len(values) < min_samples:
        return None
    mean = sum(values) / len(values)
    variance = sum((v - mean) ** 2 for v in values) / len(values)
    std = math.sqrt(variance)
    if std <= 1e-12 or not math.isfinite(std):
        return None
    z = (values[-1] - mean) / std
    return z if math.isfinite(z) else None


def _obs(
    *,
    prefix: str,
    symbol: str,
    name: str,
    timeframe: str,
    value: float | None,
    as_of: datetime,
) -> FeatureObservation:
    stamp = int(as_of.timestamp())
    return FeatureObservation(
        feature_id=f"{prefix}:{symbol}:{stamp}:{name}",
        name=name,
        timeframe=timeframe,
        value=value,
        previous_value=None,
        available_at=as_of,
        quality=FeatureQuality.READY if value is not None else FeatureQuality.MISSING,
    )


def compute_h10_funding_oi_features(
    funding_observations: Sequence[FundingRateObservation],
    oi_observations: Sequence[OpenInterestObservation],
    *,
    as_of: datetime,
    window_days: int = 30,
    min_samples: int = 16,
    timeframe: str = "1h",
) -> tuple[FeatureObservation, ...]:
    """Tính z-score funding chuẩn hóa theo giờ (`zf`) và z-score `Δln(OI)` (`zo`) cho H10."""
    cutoff = _require_aware(as_of, "as_of")
    if window_days < 1 or min_samples < 2:
        raise ValueError("window_days phải >= 1 và min_samples phải >= 2.")
    window_start = cutoff - timedelta(days=window_days)

    visible_funding = sorted(
        (
            item
            for item in funding_observations
            if window_start <= _require_aware(item.available_at, "available_at") <= cutoff
        ),
        key=lambda item: item.funding_time,
    )
    normalized_funding: list[float] = []
    for idx, item in enumerate(visible_funding):
        hours = _DEFAULT_SETTLEMENT_HOURS
        if idx > 0:
            gap_h = (
                item.funding_time - visible_funding[idx - 1].funding_time
            ).total_seconds() / 3600.0
            if gap_h > 0:
                hours = gap_h
        normalized_funding.append(float(item.funding_rate) / hours)
    zf = _zscore_latest(normalized_funding, min_samples=min_samples)

    visible_oi = sorted(
        (
            item
            for item in oi_observations
            if window_start <= _require_aware(item.available_at, "available_at") <= cutoff
            and item.quantity > _ZERO
        ),
        key=lambda item: item.observed_at,
    )
    oi_deltas: list[float] = []
    for idx in range(1, len(visible_oi)):
        ratio = float(visible_oi[idx].quantity / visible_oi[idx - 1].quantity)
        if ratio > 0:
            oi_deltas.append(math.log(ratio))
    zo = _zscore_latest(oi_deltas, min_samples=min_samples)

    symbol = (
        visible_funding[-1].symbol
        if visible_funding
        else (visible_oi[-1].symbol if visible_oi else "UNKNOWN")
    )
    return (
        _obs(
            prefix="h10",
            symbol=symbol,
            name=FEATURE_H10_FUNDING_ZSCORE,
            timeframe=timeframe,
            value=zf,
            as_of=cutoff,
        ),
        _obs(
            prefix="h10",
            symbol=symbol,
            name=FEATURE_H10_OI_DELTA_ZSCORE,
            timeframe=timeframe,
            value=zo,
            as_of=cutoff,
        ),
    )


def compute_h12_oi_taker_features(
    oi_observations: Sequence[OpenInterestObservation],
    bars: Sequence[OHLCVBar],
    *,
    as_of: datetime,
    oi_lag_steps: int = 4,
    timeframe: str = "15m",
    trade_flow_bucket: TradeFlowBucket | None = None,
) -> tuple[FeatureObservation, ...]:
    """Tính `oi_growth = ln(OI_t / OI_{t-lag})` theo contract units và Taker Imbalance H12."""
    cutoff = _require_aware(as_of, "as_of")
    if oi_lag_steps < 1:
        raise ValueError("oi_lag_steps phải >= 1.")

    visible_oi = sorted(
        (
            item
            for item in oi_observations
            if _require_aware(item.available_at, "available_at") <= cutoff and item.quantity > _ZERO
        ),
        key=lambda item: item.observed_at,
    )
    oi_growth: float | None = None
    if len(visible_oi) >= oi_lag_steps + 1:
        ratio = float(visible_oi[-1].quantity / visible_oi[-1 - oi_lag_steps].quantity)
        if ratio > 0:
            val = math.log(ratio)
            if math.isfinite(val):
                oi_growth = val

    taker_imbalance: float | None = None
    if trade_flow_bucket is not None:
        if (
            trade_flow_bucket.is_complete
            and _require_aware(trade_flow_bucket.closed_at, "closed_at") <= cutoff
            and (trade_flow_bucket.buy_quote + trade_flow_bucket.sell_quote) > _ZERO
        ):
            taker_imbalance = float(trade_flow_bucket.imbalance)
    else:
        closed_bars = sorted(
            (
                bar
                for bar in bars
                if bar.is_closed and _require_aware(bar.available_at, "available_at") <= cutoff
            ),
            key=lambda bar: bar.open_time,
        )
        if closed_bars:
            latest = closed_bars[-1]
            tbq = latest.taker_buy_quote_volume
            qv = latest.quote_volume
            if tbq is not None and qv is not None and qv > _ZERO:
                ti = (_TWO * tbq - qv) / qv
                taker_imbalance = float(ti)

    symbol = (
        visible_oi[-1].symbol
        if visible_oi
        else (
            bars[-1].symbol
            if bars
            else (trade_flow_bucket.symbol if trade_flow_bucket else "UNKNOWN")
        )
    )
    return (
        _obs(
            prefix="h12",
            symbol=symbol,
            name=FEATURE_H12_OI_GROWTH,
            timeframe=timeframe,
            value=oi_growth,
            as_of=cutoff,
        ),
        _obs(
            prefix="h12",
            symbol=symbol,
            name=FEATURE_H12_TAKER_IMBALANCE,
            timeframe=timeframe,
            value=taker_imbalance,
            as_of=cutoff,
        ),
    )


def compute_h13_cvd_features(
    bars: Sequence[OHLCVBar],
    *,
    as_of: datetime,
    session_min_bars: int = 20,
    timeframe: str = "5m",
) -> tuple[FeatureObservation, ...]:
    """Tính `CVD` tích lũy trong phiên UTC (reset 00:00 UTC) và giá trị trễ 20 nến cho H13."""
    cutoff = _require_aware(as_of, "as_of")
    if session_min_bars < 1:
        raise ValueError("session_min_bars phải >= 1.")
    session_day = cutoff.date()
    session_bars = sorted(
        (
            bar
            for bar in bars
            if bar.is_closed
            and _require_aware(bar.available_at, "available_at") <= cutoff
            and _require_aware(bar.open_time, "open_time").date() == session_day
        ),
        key=lambda bar: bar.open_time,
    )
    bar_count = float(len(session_bars)) if session_bars else None
    cvd_now: float | None = None
    cvd_lag: float | None = None

    has_complete_taker = len(session_bars) >= session_min_bars + 1 and all(
        bar.taker_buy_quote_volume is not None
        and bar.quote_volume is not None
        and bar.quote_volume > _ZERO
        for bar in session_bars
    )
    if has_complete_taker:
        cumulative = _ZERO
        series_cvd: list[Decimal] = []
        for bar in session_bars:
            tbq = bar.taker_buy_quote_volume
            qv = bar.quote_volume
            if tbq is None or qv is None:
                continue
            delta_v = _TWO * tbq - qv
            cumulative += delta_v
            series_cvd.append(cumulative)
        cvd_now = float(series_cvd[-1])
        cvd_lag = float(series_cvd[-1 - session_min_bars])

    symbol = session_bars[-1].symbol if session_bars else (bars[-1].symbol if bars else "UNKNOWN")
    return (
        _obs(
            prefix="h13",
            symbol=symbol,
            name=FEATURE_H13_CVD_SESSION,
            timeframe=timeframe,
            value=cvd_now,
            as_of=cutoff,
        ),
        _obs(
            prefix="h13",
            symbol=symbol,
            name=FEATURE_H13_CVD_LAG20,
            timeframe=timeframe,
            value=cvd_lag,
            as_of=cutoff,
        ),
        _obs(
            prefix="h13",
            symbol=symbol,
            name=FEATURE_H13_SESSION_BAR_COUNT,
            timeframe=timeframe,
            value=bar_count,
            as_of=cutoff,
        ),
    )


def compute_signed_flow_3s(
    trades: Sequence[AggTradeEvent],
    *,
    as_of: datetime,
    window: timedelta = timedelta(seconds=3),
) -> Decimal | None:
    """Tính `TF = (buy_qty - sell_qty) / (buy_qty + sell_qty)` 3s cho H14; mất sequence → None."""
    cutoff = _require_aware(as_of, "as_of")
    if window <= timedelta(0):
        raise ValueError("window phải dương.")
    window_start = cutoff - window
    visible = sorted(
        (
            tr
            for tr in trades
            if _require_aware(tr.received_at, "received_at") <= cutoff
            and window_start < _require_aware(tr.trade_time, "trade_time") <= cutoff
        ),
        key=lambda tr: tr.aggregate_id,
    )
    if not visible:
        return None
    for idx in range(1, len(visible)):
        if visible[idx].aggregate_id != visible[idx - 1].aggregate_id + 1:
            return None
    buy_qty = sum((tr.quantity for tr in visible if not tr.buyer_is_maker), _ZERO)
    sell_qty = sum((tr.quantity for tr in visible if tr.buyer_is_maker), _ZERO)
    total = buy_qty + sell_qty
    if total <= _ZERO:
        return None
    return (buy_qty - sell_qty) / total


__all__ = [
    "FEATURE_H10_FUNDING_ZSCORE",
    "FEATURE_H10_OI_DELTA_ZSCORE",
    "FEATURE_H12_OI_GROWTH",
    "FEATURE_H12_TAKER_IMBALANCE",
    "FEATURE_H13_CVD_LAG20",
    "FEATURE_H13_CVD_SESSION",
    "FEATURE_H13_SESSION_BAR_COUNT",
    "compute_h10_funding_oi_features",
    "compute_h12_oi_taker_features",
    "compute_h13_cvd_features",
    "compute_signed_flow_3s",
]
