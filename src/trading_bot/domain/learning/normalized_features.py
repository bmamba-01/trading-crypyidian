"""Bộ feature học bất biến theo quy mô giá (scale-invariant) cho AI-5 / WP-06.

Giải quyết vấn đề lệch quy mô giá khi huấn luyện cohort đa coin (ví dụ BTC ~$65.000
so với PUMP ~$0,004): toàn bộ feature đều được chuẩn hóa không đơn vị hoặc tương đối
theo giá đóng/trung bình khối lượng tại đúng thời điểm quyết định (`decision_time`),
không rò rỉ dữ liệu tương lai, bảo đảm parity tuyệt đối giữa replay offline và runtime.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from trading_bot.domain.market.features import (
    adx_dmi,
    atr_pct,
    efficiency_ratio,
    ema,
    realized_volatility,
    rsi,
)
from trading_bot.domain.market.models import OHLCVBar
from trading_bot.domain.strategy.contracts import DecisionSnapshot

SCALE_INVARIANT_FEATURE_SCHEMA_VERSION = "ai5-scale-invariant-v1"
MIN_BARS_REQUIRED = 41
SCALE_INVARIANT_FEATURE_NAMES: tuple[str, ...] = (
    "atr_pct_14",
    "adx_14_norm",
    "efficiency_ratio_40",
    "rsi_14_norm",
    "realized_volatility_20",
    "ema_distance_20_pct",
    "volume_ratio_20",
    "bar_return_1",
    "hour_sin",
    "hour_cos",
    "estimated_cost_r",
)


@dataclass(frozen=True, slots=True)
class ScaleInvariantFeatureVector:
    """Vector feature đã chuẩn hóa bất biến theo quy mô giá kèm schema/values hash."""

    schema_version: str
    schema_hash: str
    features: tuple[tuple[str, float], ...]
    values_hash: str


def scale_invariant_schema_hash() -> str:
    """Hash SHA-256 ổn định cho schema vector scale-invariant v1."""
    payload = {
        "schema_version": SCALE_INVARIANT_FEATURE_SCHEMA_VERSION,
        "feature_names": list(SCALE_INVARIANT_FEATURE_NAMES),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def extract_scale_invariant_features_from_bars(
    bars: Sequence[OHLCVBar],
    *,
    decision_time: datetime,
    estimated_cost_r: float = 0.0,
) -> ScaleInvariantFeatureVector:
    """Trích xuất bộ 11 feature bất biến theo quy mô giá từ chuỗi nến đã đóng.

    Chỉ sử dụng nến có `available_at <= decision_time` để chống lookahead tuyệt đối.
    """
    if decision_time.tzinfo is None or decision_time.utcoffset() is None:
        raise ValueError("decision_time phải có múi giờ (timezone-aware).")
    if not math.isfinite(estimated_cost_r) or estimated_cost_r < 0.0:
        raise ValueError("estimated_cost_r phải hữu hạn và không âm.")

    cutoff = decision_time.astimezone(UTC)
    eligible = [bar for bar in bars if bar.available_at.astimezone(UTC) <= cutoff]
    if len(eligible) < MIN_BARS_REQUIRED:
        raise ValueError(
            f"Cần tối thiểu {MIN_BARS_REQUIRED} nến đã đóng trước decision_time "
            f"(hiện có {len(eligible)})."
        )

    opens = [float(bar.open) for bar in eligible]
    highs = [float(bar.high) for bar in eligible]
    lows = [float(bar.low) for bar in eligible]
    closes = [float(bar.close) for bar in eligible]
    volumes = [float(bar.volume) for bar in eligible]

    last_open = opens[-1]
    last_close = closes[-1]
    if last_open <= 0.0 or last_close <= 0.0:
        raise ValueError("Giá mở/đóng nến quyết định phải dương.")

    atr_pct_val = atr_pct(highs, lows, closes, 14)[-1]
    _, _, _, adx_series = adx_dmi(highs, lows, closes, 14)
    adx_val = adx_series[-1]
    er_val = efficiency_ratio(closes, 40)[-1]
    rsi_val = rsi(closes, 14)[-1]
    rv_val = realized_volatility(closes, 20)[-1]
    ema20_val = ema(closes, 20)[-1]

    if any(
        val is None or not math.isfinite(val)
        for val in (atr_pct_val, adx_val, er_val, rsi_val, rv_val, ema20_val)
    ):
        raise ValueError("Thiếu warmup hoặc tồn tại giá trị chỉ báo không hữu hạn.")

    assert atr_pct_val is not None
    assert adx_val is not None
    assert er_val is not None
    assert rsi_val is not None
    assert rv_val is not None
    assert ema20_val is not None

    mean_vol_20 = math.fsum(volumes[-20:]) / 20.0
    vol_ratio = (volumes[-1] / mean_vol_20) if mean_vol_20 > 0.0 else 1.0
    vol_ratio_log = math.log1p(max(0.0, min(vol_ratio, 50.0)))

    hour_fraction = (cutoff.hour + cutoff.minute / 60.0) / 24.0
    angle = 2.0 * math.pi * hour_fraction

    features: tuple[tuple[str, float], ...] = (
        ("atr_pct_14", float(atr_pct_val)),
        ("adx_14_norm", float(adx_val) / 100.0),
        ("efficiency_ratio_40", float(er_val)),
        ("rsi_14_norm", (float(rsi_val) - 50.0) / 50.0),
        ("realized_volatility_20", float(rv_val)),
        ("ema_distance_20_pct", (last_close - float(ema20_val)) / last_close),
        ("volume_ratio_20", float(vol_ratio_log)),
        ("bar_return_1", (last_close - last_open) / last_open),
        ("hour_sin", math.sin(angle)),
        ("hour_cos", math.cos(angle)),
        ("estimated_cost_r", float(estimated_cost_r)),
    )
    if any(not math.isfinite(value) for _, value in features):
        raise ValueError("Vector feature chứa giá trị không hữu hạn.")

    values_json = json.dumps(
        [[name, round(val, 12)] for name, val in features],
        separators=(",", ":"),
    ).encode("utf-8")
    return ScaleInvariantFeatureVector(
        schema_version=SCALE_INVARIANT_FEATURE_SCHEMA_VERSION,
        schema_hash=scale_invariant_schema_hash(),
        features=features,
        values_hash=hashlib.sha256(values_json).hexdigest(),
    )


def extract_scale_invariant_features(
    snapshot: DecisionSnapshot,
    *,
    estimated_cost_r: float = 0.0,
) -> ScaleInvariantFeatureVector:
    """Trích xuất vector scale-invariant trực tiếp từ chuỗi chính của `DecisionSnapshot`."""
    if not snapshot.series:
        raise ValueError("DecisionSnapshot phải có ít nhất một chuỗi nến.")
    primary_bars = snapshot.series[0].bars
    return extract_scale_invariant_features_from_bars(
        primary_bars,
        decision_time=snapshot.decision_time,
        estimated_cost_r=estimated_cost_r,
    )
