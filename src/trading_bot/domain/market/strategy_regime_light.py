"""Đèn chế độ thị trường theo từng chiến lược (MI-3 / CRY-77).

Chỉ đọc điều kiện bối cảnh đã khai báo của từng chiến lược (không phải mô hình dự báo):
- Nhóm Trend / Breakout (H01, H03, H04, H08, H09, H17, H19, H20, VOL-BREAKOUT):
  ADX(14) >= ngưỡng xu hướng (mặc định 20; H03-v4 >= 22) và giá/EMA đồng thuận phía EMA200.
- Nhóm Range / Mean-Reversion (H02, H05, H06, H15, H16, H18, MEAN-REVERT):
  ADX(14) < 18 và ER40 < 0.25.
- Nhóm Microstructure / Liquidation / Funding / Scalping (H07, H10..H14, SCALP):
  Biến động ATR% lành mạnh (0.05%..3.5%) và thanh khoản/ADX đủ điều kiện.

Tính cả thời gian đã ở trạng thái đèn hiện tại (theo nến và theo giây) bằng cách duyệt
nhân quả trên chuỗi nến đã đóng.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from trading_bot.domain.market.features import adx_dmi, atr, efficiency_ratio, ema
from trading_bot.domain.market.models import OHLCVBar

MI3_VERSION = "mi3-regime-light-v1"
MI3_NOTE_VI = "Chỉ đọc điều kiện bối cảnh đã khai báo của chiến lược, không phải dự báo."


class RegimeLightColor(StrEnum):
    """Màu đèn chế độ thị trường theo điều kiện bối cảnh."""

    GREEN = "GREEN"
    YELLOW = "YELLOW"
    RED = "RED"


_COLOR_LABEL_VI: dict[RegimeLightColor, str] = {
    RegimeLightColor.GREEN: "Thuận lợi",
    RegimeLightColor.YELLOW: "Chuyển tiếp",
    RegimeLightColor.RED: "Không thuận lợi",
}


class StrategyRegimeFamily(StrEnum):
    """Nhóm bối cảnh chế độ thị trường của chiến lược."""

    TREND = "TREND"
    RANGE = "RANGE"
    MICROSTRUCTURE = "MICROSTRUCTURE"


_FAMILY_LABEL_VI: dict[StrategyRegimeFamily, str] = {
    StrategyRegimeFamily.TREND: "Xu hướng / Phá vỡ",
    StrategyRegimeFamily.RANGE: "Đi ngang / Hồi quy trung bình",
    StrategyRegimeFamily.MICROSTRUCTURE: "Vi cấu trúc / Thanh lý / Scalping",
}


@dataclass(frozen=True, slots=True)
class RegimeConditionCheck:
    """Một điều kiện bối cảnh cụ thể của chiến lược."""

    name: str
    label_vi: str
    actual_value: float | None
    threshold: str
    passed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label_vi": self.label_vi,
            "actual_value": (
                round(self.actual_value, 4) if self.actual_value is not None else None
            ),
            "threshold": self.threshold,
            "passed": self.passed,
        }


@dataclass(frozen=True, slots=True)
class StrategyRegimeLight:
    """Kết quả đèn chế độ thị trường MI-3 kèm thời gian ở trạng thái hiện tại."""

    color: RegimeLightColor
    label_vi: str
    strategy_id: str
    family: StrategyRegimeFamily
    family_label_vi: str
    satisfied_count: int
    total_conditions: int
    conditions: tuple[RegimeConditionCheck, ...]
    state_since: datetime | None
    duration_bars: int
    duration_seconds: int
    duration_text_vi: str
    note_vi: str = MI3_NOTE_VI

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": MI3_VERSION,
            "color": self.color.value,
            "label_vi": self.label_vi,
            "strategy_id": self.strategy_id,
            "family": self.family.value,
            "family_label_vi": self.family_label_vi,
            "satisfied_count": self.satisfied_count,
            "total_conditions": self.total_conditions,
            "conditions": [item.to_dict() for item in self.conditions],
            "state_since": self.state_since.isoformat() if self.state_since is not None else None,
            "duration_bars": self.duration_bars,
            "duration_seconds": self.duration_seconds,
            "duration_text_vi": self.duration_text_vi,
            "note_vi": self.note_vi,
        }


def classify_strategy_regime_family(strategy_id: str) -> StrategyRegimeFamily:
    """Ánh xạ ``strategy_id`` / ``release_id`` sang họ bối cảnh chế độ thị trường."""
    key = strategy_id.strip().lower()
    if any(
        token in key
        for token in ("h02", "h05", "h06", "h15", "h16", "h18", "mean-revert", "mean_revert")
    ):
        return StrategyRegimeFamily.RANGE
    if any(
        token in key
        for token in ("h07", "h10", "h11", "h12", "h13", "h14", "scalp", "liquidation", "micro")
    ):
        return StrategyRegimeFamily.MICROSTRUCTURE
    return StrategyRegimeFamily.TREND


def _bar_field(bar: OHLCVBar | Mapping[str, Any], name: str, fallback: str = "") -> Any:
    if isinstance(bar, Mapping):
        if name in bar and bar[name] is not None:
            return bar[name]
        if fallback and fallback in bar:
            return bar[fallback]
        return None
    val = getattr(bar, name, None)
    if val is None and fallback:
        val = getattr(bar, fallback, None)
    return val


def _to_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=UTC)
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def _extract_ohlcv(
    bars: Sequence[OHLCVBar | Mapping[str, Any]],
) -> tuple[list[float], list[float], list[float], list[datetime | None]]:
    highs: list[float] = []
    lows: list[float] = []
    closes: list[float] = []
    times: list[datetime | None] = []
    for bar in bars:
        high_v = _bar_field(bar, "high")
        low_v = _bar_field(bar, "low")
        close_v = _bar_field(bar, "close")
        if high_v is None or low_v is None or close_v is None:
            continue
        fh, fl, fc = float(high_v), float(low_v), float(close_v)
        if not (math.isfinite(fh) and math.isfinite(fl) and math.isfinite(fc)) or fc <= 0:
            continue
        highs.append(fh)
        lows.append(fl)
        closes.append(fc)
        t = _to_datetime(_bar_field(bar, "close_time", "open_time") or _bar_field(bar, "time"))
        times.append(t)
    return highs, lows, closes, times


def _format_duration_vi(seconds: int, bars_count: int) -> str:
    if bars_count <= 0:
        return "Chưa đủ dữ liệu"
    if seconds <= 0:
        return f"{bars_count} nến"
    minutes = seconds // 60
    hours, rem_min = divmod(minutes, 60)
    days, rem_hours = divmod(hours, 24)
    parts: list[str] = []
    if days > 0:
        parts.append(f"{days} ngày")
    if rem_hours > 0:
        parts.append(f"{rem_hours} giờ")
    if rem_min > 0 and days == 0:
        parts.append(f"{rem_min} phút")
    text = " ".join(parts) if parts else f"{seconds} giây"
    return f"{text} ({bars_count} nến)"


def _evaluate_at_index(
    *,
    idx: int,
    family: StrategyRegimeFamily,
    adx_threshold: float,
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    adx_series: Sequence[float | None],
    er40_series: Sequence[float | None],
    atr_series: Sequence[float | None],
    ema20_series: Sequence[float | None],
    ema50_series: Sequence[float | None],
    ema200_series: Sequence[float | None],
    higher_bias_up: bool | None,
) -> tuple[RegimeLightColor, tuple[RegimeConditionCheck, ...]]:
    adx_val = adx_series[idx]
    er_val = er40_series[idx]
    atr_val = atr_series[idx]
    ema20_val = ema20_series[idx]
    ema50_val = ema50_series[idx]
    ema200_val = ema200_series[idx]
    close_val = closes[idx]

    if adx_val is None or atr_val is None:
        return RegimeLightColor.RED, (
            RegimeConditionCheck(
                name="warmup",
                label_vi="Dữ liệu chỉ báo sẵn sàng",
                actual_value=None,
                threshold="Đủ nến ADX(14)/ATR(14)",
                passed=False,
            ),
        )

    if family is StrategyRegimeFamily.RANGE:
        cond_adx = RegimeConditionCheck(
            name="adx_14",
            label_vi="ADX(14) thị trường đi ngang",
            actual_value=adx_val,
            threshold="< 18.0",
            passed=adx_val < 18.0,
        )
        er_passed = er_val is not None and er_val < 0.25
        cond_er = RegimeConditionCheck(
            name="er_40",
            label_vi="Efficiency Ratio ER(40)",
            actual_value=er_val,
            threshold="< 0.25",
            passed=er_passed,
        )
        checks = (cond_adx, cond_er)
        if cond_adx.passed and cond_er.passed:
            return RegimeLightColor.GREEN, checks
        if cond_adx.passed or cond_er.passed or adx_val < 22.0:
            return RegimeLightColor.YELLOW, checks
        return RegimeLightColor.RED, checks

    if family is StrategyRegimeFamily.MICROSTRUCTURE:
        atr_pct = atr_val / close_val if close_val > 0 else None
        healthy_vol = atr_pct is not None and 0.0005 <= atr_pct <= 0.035
        cond_vol = RegimeConditionCheck(
            name="atr_pct",
            label_vi="Biến động ATR%",
            actual_value=atr_pct * 100.0 if atr_pct is not None else None,
            threshold="0.05% – 3.50%",
            passed=healthy_vol,
        )
        cond_act = RegimeConditionCheck(
            name="adx_activity",
            label_vi="Độ hoạt động xu hướng ADX(14)",
            actual_value=adx_val,
            threshold=">= 14.0",
            passed=adx_val >= 14.0,
        )
        checks = (cond_vol, cond_act)
        if healthy_vol and cond_act.passed:
            return RegimeLightColor.GREEN, checks
        if healthy_vol or cond_act.passed:
            return RegimeLightColor.YELLOW, checks
        return RegimeLightColor.RED, checks

    # TREND / BREAKOUT
    cond_adx = RegimeConditionCheck(
        name="adx_14",
        label_vi="Sức mạnh xu hướng ADX(14)",
        actual_value=adx_val,
        threshold=f">= {adx_threshold:.1f}",
        passed=adx_val >= adx_threshold,
    )
    if higher_bias_up is not None:
        trend_aligned = (
            ema20_val is not None
            and ema50_val is not None
            and (
                (higher_bias_up and ema20_val >= ema50_val)
                or (not higher_bias_up and ema20_val <= ema50_val)
            )
        )
        bias_label = "Giá cùng phía EMA200 khung lớn & EMA20/50 đồng thuận"
        bias_val = 1.0 if trend_aligned else 0.0
    elif ema200_val is not None and ema20_val is not None and ema50_val is not None:
        trend_aligned = (close_val >= ema200_val and ema20_val >= ema50_val) or (
            close_val < ema200_val and ema20_val < ema50_val
        )
        bias_label = "Giá cùng phía EMA200 & EMA20/50 đồng thuận"
        bias_val = close_val - ema200_val
    elif ema20_val is not None and ema50_val is not None:
        trend_aligned = (close_val >= ema50_val and ema20_val >= ema50_val) or (
            close_val < ema50_val and ema20_val < ema50_val
        )
        bias_label = "Cấu trúc xu hướng EMA20/50"
        bias_val = ema20_val - ema50_val
    else:
        trend_aligned = False
        bias_label = "Cấu trúc xu hướng EMA"
        bias_val = None

    cond_bias = RegimeConditionCheck(
        name="trend_structure",
        label_vi=bias_label,
        actual_value=bias_val,
        threshold="Đồng thuận hướng",
        passed=trend_aligned,
    )
    checks = (cond_adx, cond_bias)
    if cond_adx.passed and cond_bias.passed:
        return RegimeLightColor.GREEN, checks
    if cond_adx.passed or cond_bias.passed or adx_val >= (adx_threshold - 4.0):
        return RegimeLightColor.YELLOW, checks
    return RegimeLightColor.RED, checks


def evaluate_strategy_regime_light(
    bars: Sequence[OHLCVBar | Mapping[str, Any]],
    *,
    strategy_id: str,
    higher_bars: Sequence[OHLCVBar | Mapping[str, Any]] = (),
    as_of: datetime | None = None,
) -> StrategyRegimeLight:
    """Đánh giá đèn chế độ thị trường MI-3 và thời gian duy trì trạng thái hiện tại."""
    family = classify_strategy_regime_family(strategy_id)
    adx_threshold = 22.0 if "v4" in strategy_id.lower() else 20.0

    highs, lows, closes, times = _extract_ohlcv(bars)
    if len(closes) < 30:
        return StrategyRegimeLight(
            color=RegimeLightColor.RED,
            label_vi=_COLOR_LABEL_VI[RegimeLightColor.RED],
            strategy_id=strategy_id,
            family=family,
            family_label_vi=_FAMILY_LABEL_VI[family],
            satisfied_count=0,
            total_conditions=1,
            conditions=(
                RegimeConditionCheck(
                    name="min_bars",
                    label_vi="Số nến lịch sử tối thiểu",
                    actual_value=float(len(closes)),
                    threshold=">= 30 nến",
                    passed=False,
                ),
            ),
            state_since=None,
            duration_bars=0,
            duration_seconds=0,
            duration_text_vi="Chưa đủ dữ liệu",
        )

    _, _, _, adx_series = adx_dmi(highs, lows, closes, 14)
    er40_series = efficiency_ratio(closes, 40) if len(closes) > 40 else tuple([None] * len(closes))
    atr_series = atr(highs, lows, closes, 14)
    ema20_series = ema(closes, 20)
    ema50_series = ema(closes, 50) if len(closes) >= 50 else tuple([None] * len(closes))
    ema200_series = ema(closes, 200) if len(closes) >= 200 else tuple([None] * len(closes))

    higher_bias_up: bool | None = None
    if higher_bars:
        _, _, h_closes, _ = _extract_ohlcv(higher_bars)
        if len(h_closes) >= 200:
            h_ema200 = ema(h_closes, 200)[-1]
            if h_ema200 is not None:
                higher_bias_up = h_closes[-1] >= h_ema200

    last_idx = len(closes) - 1
    current_color, current_checks = _evaluate_at_index(
        idx=last_idx,
        family=family,
        adx_threshold=adx_threshold,
        highs=highs,
        lows=lows,
        closes=closes,
        adx_series=adx_series,
        er40_series=er40_series,
        atr_series=atr_series,
        ema20_series=ema20_series,
        ema50_series=ema50_series,
        ema200_series=ema200_series,
        higher_bias_up=higher_bias_up,
    )

    # Quét lùi nhân quả tối đa 240 nến để tính thời gian đã ở trạng thái current_color
    start_scan = max(29, last_idx - 239)
    streak_start_idx = last_idx
    for idx in range(last_idx - 1, start_scan - 1, -1):
        prev_color, _ = _evaluate_at_index(
            idx=idx,
            family=family,
            adx_threshold=adx_threshold,
            highs=highs,
            lows=lows,
            closes=closes,
            adx_series=adx_series,
            er40_series=er40_series,
            atr_series=atr_series,
            ema20_series=ema20_series,
            ema50_series=ema50_series,
            ema200_series=ema200_series,
            higher_bias_up=higher_bias_up,
        )
        if prev_color is not current_color:
            break
        streak_start_idx = idx

    duration_bars = last_idx - streak_start_idx + 1
    state_since = times[streak_start_idx]
    end_time = as_of or times[last_idx]
    duration_seconds = (
        max(0, int((end_time - state_since).total_seconds()))
        if state_since is not None and end_time is not None
        else 0
    )
    if duration_seconds == 0 and duration_bars >= 1 and last_idx >= 1:
        t_prev = times[last_idx - 1]
        t_cur = times[last_idx]
        if t_prev is not None and t_cur is not None:
            bar_sec = max(60, int((t_cur - t_prev).total_seconds()))
            duration_seconds = bar_sec * duration_bars

    satisfied = sum(1 for item in current_checks if item.passed)
    return StrategyRegimeLight(
        color=current_color,
        label_vi=_COLOR_LABEL_VI[current_color],
        strategy_id=strategy_id,
        family=family,
        family_label_vi=_FAMILY_LABEL_VI[family],
        satisfied_count=satisfied,
        total_conditions=len(current_checks),
        conditions=current_checks,
        state_since=state_since,
        duration_bars=duration_bars,
        duration_seconds=duration_seconds,
        duration_text_vi=_format_duration_vi(duration_seconds, duration_bars),
    )
