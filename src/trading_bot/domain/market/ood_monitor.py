"""Giám sát 'ngoài vùng đã kiểm thử' OOD theo phân vị (MI-4 / CRY-78).

So sánh trạng thái thị trường hiện tại (ATR%, ADX(14), |funding_rate|) với phân phối
tham chiếu trong giai đoạn backtest/PAPER (BT-1) để cảnh báo khi điều kiện hiện tại
rơi vào vùng cực đoan (mặc định >= phân vị 95). Không tự tắt bot; chỉ cảnh báo minh bạch.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from trading_bot.domain.market.features import adx_dmi, atr
from trading_bot.domain.market.models import OHLCVBar

MI4_VERSION = "mi4-ood-monitor-v1"
DEFAULT_MIN_SAMPLES = 30
DEFAULT_WARNING_PERCENTILE = 90.0
DEFAULT_OOD_PERCENTILE = 95.0


class OodStatus(StrEnum):
    """Trạng thái so sánh phân phối hiện tại so với dữ liệu đã kiểm thử."""

    IN_DISTRIBUTION = "IN_DISTRIBUTION"
    NEAR_BOUNDARY = "NEAR_BOUNDARY"
    OUT_OF_DISTRIBUTION = "OUT_OF_DISTRIBUTION"
    INSUFFICIENT_REFERENCE = "INSUFFICIENT_REFERENCE"


_STATUS_LABEL_VI: dict[OodStatus, str] = {
    OodStatus.IN_DISTRIBUTION: "Trong vùng kiểm thử",
    OodStatus.NEAR_BOUNDARY: "Cận biên vùng kiểm thử",
    OodStatus.OUT_OF_DISTRIBUTION: "Ngoài vùng đã kiểm thử",
    OodStatus.INSUFFICIENT_REFERENCE: "Chưa đủ dữ liệu tham chiếu",
}


@dataclass(frozen=True, slots=True)
class OodMetricPercentile:
    """Phân vị của một trục đặc trưng so với phân phối tham chiếu."""

    metric: str
    label_vi: str
    current_value: float
    percentile: float
    status: OodStatus
    reference_p50: float
    reference_p95: float
    sample_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "label_vi": self.label_vi,
            "current_value": round(self.current_value, 6),
            "percentile": round(self.percentile, 1),
            "status": self.status.value,
            "status_label_vi": _STATUS_LABEL_VI[self.status],
            "reference_p50": round(self.reference_p50, 6),
            "reference_p95": round(self.reference_p95, 6),
            "sample_count": self.sample_count,
        }


@dataclass(frozen=True, slots=True)
class OodReferenceDistribution:
    """Phân phối tham chiếu tích lũy từ giai đoạn kiểm thử BT-1 / PAPER."""

    window_label: str
    atr_pct_values: tuple[float, ...]
    adx_values: tuple[float, ...]
    funding_abs_values: tuple[float, ...] = ()


@dataclass(frozen=True, slots=True)
class OodAssessment:
    """Kết quả đánh giá ngoài vùng đã kiểm thử (MI-4)."""

    status: OodStatus
    is_ood: bool
    summary_vi: str
    warnings_vi: tuple[str, ...]
    metrics: tuple[OodMetricPercentile, ...]
    reference_window_label: str
    reference_sample_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": MI4_VERSION,
            "status": self.status.value,
            "status_label_vi": _STATUS_LABEL_VI[self.status],
            "is_ood": self.is_ood,
            "summary_vi": self.summary_vi,
            "warnings_vi": list(self.warnings_vi),
            "metrics": [item.to_dict() for item in self.metrics],
            "reference_window_label": self.reference_window_label,
            "reference_sample_count": self.reference_sample_count,
        }


def _extract_hlc(
    bars: Sequence[OHLCVBar | Mapping[str, Any]],
) -> tuple[list[float], list[float], list[float]]:
    highs: list[float] = []
    lows: list[float] = []
    closes: list[float] = []
    for bar in bars:
        if isinstance(bar, Mapping):
            high_v, low_v, close_v = bar.get("high"), bar.get("low"), bar.get("close")
        else:
            high_v = getattr(bar, "high", None)
            low_v = getattr(bar, "low", None)
            close_v = getattr(bar, "close", None)
        if high_v is None or low_v is None or close_v is None:
            continue
        fh, fl, fc = float(high_v), float(low_v), float(close_v)
        if not (math.isfinite(fh) and math.isfinite(fl) and math.isfinite(fc)) or fc <= 0:
            continue
        highs.append(fh)
        lows.append(fl)
        closes.append(fc)
    return highs, lows, closes


def _empirical_percentile(sorted_ref: Sequence[float], value: float) -> float:
    n = len(sorted_ref)
    if n == 0:
        return 50.0
    below = sum(1 for item in sorted_ref if item < value)
    equal = sum(1 for item in sorted_ref if item == value)
    return ((below + 0.5 * equal) / n) * 100.0


def _quantile(sorted_ref: Sequence[float], q: float) -> float:
    n = len(sorted_ref)
    if n == 0:
        return 0.0
    pos = (n - 1) * q
    lo = int(math.floor(pos))
    hi = min(n - 1, lo + 1)
    frac = pos - lo
    return sorted_ref[lo] * (1.0 - frac) + sorted_ref[hi] * frac


def build_ood_reference_from_bars(
    bars: Sequence[OHLCVBar | Mapping[str, Any]],
    *,
    funding_rates: Sequence[float] = (),
    window_label: str = "backtest/lịch sử kiểm thử",
) -> OodReferenceDistribution:
    """Trích xuất phân phối tham chiếu ATR%, ADX(14) và |funding_rate| từ chuỗi lịch sử."""
    highs, lows, closes = _extract_hlc(bars)
    atr_pcts: list[float] = []
    adxs: list[float] = []
    if len(closes) >= 29:
        atr_series = atr(highs, lows, closes, 14)
        _, _, _, adx_series = adx_dmi(highs, lows, closes, 14)
        for idx in range(len(closes)):
            a = atr_series[idx]
            if a is not None and closes[idx] > 0 and math.isfinite(a):
                atr_pcts.append((a / closes[idx]) * 100.0)
            d = adx_series[idx]
            if d is not None and math.isfinite(d):
                adxs.append(d)

    fund_abs = tuple(sorted(abs(float(val)) for val in funding_rates if math.isfinite(float(val))))
    return OodReferenceDistribution(
        window_label=window_label,
        atr_pct_values=tuple(sorted(atr_pcts)),
        adx_values=tuple(sorted(adxs)),
        funding_abs_values=fund_abs,
    )


def _evaluate_axis(
    *,
    metric: str,
    label_vi: str,
    current_value: float,
    ref_values: Sequence[float],
    warning_pct: float,
    ood_pct: float,
) -> OodMetricPercentile:
    ordered = sorted(ref_values)
    pct = _empirical_percentile(ordered, current_value)
    if pct >= ood_pct:
        status = OodStatus.OUT_OF_DISTRIBUTION
    elif pct >= warning_pct:
        status = OodStatus.NEAR_BOUNDARY
    else:
        status = OodStatus.IN_DISTRIBUTION
    return OodMetricPercentile(
        metric=metric,
        label_vi=label_vi,
        current_value=current_value,
        percentile=pct,
        status=status,
        reference_p50=_quantile(ordered, 0.50),
        reference_p95=_quantile(ordered, 0.95),
        sample_count=len(ordered),
    )


def assess_ood_against_reference(
    bars: Sequence[OHLCVBar | Mapping[str, Any]],
    *,
    reference: OodReferenceDistribution,
    current_funding_rate: float | None = None,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    warning_percentile: float = DEFAULT_WARNING_PERCENTILE,
    ood_percentile: float = DEFAULT_OOD_PERCENTILE,
) -> OodAssessment:
    """So sánh ATR%, ADX(14) và |funding| hiện tại với phân phối tham chiếu BT-1."""
    ref_count = min(len(reference.atr_pct_values), len(reference.adx_values))
    if ref_count < min_samples:
        return OodAssessment(
            status=OodStatus.INSUFFICIENT_REFERENCE,
            is_ood=False,
            summary_vi=(
                f"Chưa đủ dữ liệu tham chiếu ({ref_count}/{min_samples} mẫu) để đánh giá OOD."
            ),
            warnings_vi=(),
            metrics=(),
            reference_window_label=reference.window_label,
            reference_sample_count=ref_count,
        )

    highs, lows, closes = _extract_hlc(bars)
    if len(closes) < 29:
        return OodAssessment(
            status=OodStatus.INSUFFICIENT_REFERENCE,
            is_ood=False,
            summary_vi="Chưa đủ nến hiện tại (cần >= 29 nến) để tính ATR% và ADX(14).",
            warnings_vi=(),
            metrics=(),
            reference_window_label=reference.window_label,
            reference_sample_count=ref_count,
        )

    atr_val = atr(highs, lows, closes, 14)[-1]
    _, _, _, adx_series = adx_dmi(highs, lows, closes, 14)
    adx_val = adx_series[-1]
    if atr_val is None or adx_val is None or closes[-1] <= 0:
        return OodAssessment(
            status=OodStatus.INSUFFICIENT_REFERENCE,
            is_ood=False,
            summary_vi="Chỉ báo ATR%/ADX hiện tại chưa sẵn sàng.",
            warnings_vi=(),
            metrics=(),
            reference_window_label=reference.window_label,
            reference_sample_count=ref_count,
        )

    cur_atr_pct = (atr_val / closes[-1]) * 100.0
    evaluated: list[OodMetricPercentile] = [
        _evaluate_axis(
            metric="atr_pct",
            label_vi="Biến động (ATR%)",
            current_value=cur_atr_pct,
            ref_values=reference.atr_pct_values,
            warning_pct=warning_percentile,
            ood_pct=ood_percentile,
        ),
        _evaluate_axis(
            metric="adx_14",
            label_vi="Sức mạnh xu hướng (ADX 14)",
            current_value=adx_val,
            ref_values=reference.adx_values,
            warning_pct=warning_percentile,
            ood_pct=ood_percentile,
        ),
    ]

    if current_funding_rate is not None and len(reference.funding_abs_values) >= min_samples:
        evaluated.append(
            _evaluate_axis(
                metric="funding_abs",
                label_vi="Độ lớn Funding Rate",
                current_value=abs(float(current_funding_rate)),
                ref_values=reference.funding_abs_values,
                warning_pct=warning_percentile,
                ood_pct=ood_percentile,
            )
        )

    warnings: list[str] = []
    for item in evaluated:
        if item.status is OodStatus.OUT_OF_DISTRIBUTION:
            pct_int = int(round(item.percentile))
            warnings.append(
                f"{item.label_vi} hiện tại ở phân vị {pct_int} so với {reference.window_label} "
                f"— kết quả kiểm thử có thể không còn đại diện."
            )

    if any(item.status is OodStatus.OUT_OF_DISTRIBUTION for item in evaluated):
        overall = OodStatus.OUT_OF_DISTRIBUTION
        is_ood = True
        summary = warnings[0]
    elif any(item.status is OodStatus.NEAR_BOUNDARY for item in evaluated):
        overall = OodStatus.NEAR_BOUNDARY
        is_ood = False
        top = max(evaluated, key=lambda x: x.percentile)
        summary = (
            f"{top.label_vi} đang tiệm cận biên vùng kiểm thử "
            f"(phân vị {int(round(top.percentile))})."
        )
    else:
        overall = OodStatus.IN_DISTRIBUTION
        is_ood = False
        summary = "Biến động, ADX và funding hiện nằm trong vùng phân phối đã kiểm thử."

    return OodAssessment(
        status=overall,
        is_ood=is_ood,
        summary_vi=summary,
        warnings_vi=tuple(warnings),
        metrics=tuple(evaluated),
        reference_window_label=reference.window_label,
        reference_sample_count=ref_count,
    )
