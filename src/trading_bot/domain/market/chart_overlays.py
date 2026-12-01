"""Lớp chỉ báo hiển thị tùy chọn trên `/admin/chart` (IND-6 / CRY-74).

Các chỉ báo trong module này (Supertrend, Ichimoku Cloud) CHỈ phục vụ hiển thị trực quan
cho người quen TradingView; tuyệt đối không đưa vào rule giao dịch hay ``FEATURES_BY_RELEASE``.
Đặc biệt, ``Chikou Span`` vẽ giá đóng cửa hiện tại lùi 26 nến — không được dùng làm tín
hiệu tại nến quá khứ để tránh rò rỉ tương lai (lookahead bias).
"""

from __future__ import annotations

from collections.abc import Sequence

from trading_bot.domain.market.features import atr

IND6_DISPLAY_FORMULA_VERSION = "ind6-v1"


def supertrend_overlay(
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    *,
    period: int = 10,
    multiplier: float = 3.0,
) -> tuple[list[float | None], list[float | None]]:
    """Tính hai chuỗi ``(supertrend_up, supertrend_down)`` chỉ để vẽ trên biểu đồ.

    Dùng ATR Wilder chuẩn từ ``features.atr`` với ``period`` mặc định 10 và hệ số
    ``multiplier`` mặc định 3.0. Tại mỗi nến chỉ một trong hai chuỗi khác ``None``.
    """
    if period <= 0:
        raise ValueError("period của Supertrend phải lớn hơn 0.")
    if multiplier <= 0:
        raise ValueError("multiplier của Supertrend phải lớn hơn 0.")
    n = len(closes)
    if not (len(highs) == len(lows) == n):
        raise ValueError("Độ dài highs, lows, closes phải bằng nhau.")

    up_series: list[float | None] = [None] * n
    down_series: list[float | None] = [None] * n
    if n < period:
        return up_series, down_series

    atr_values = atr(highs, lows, closes, period)
    final_upper: float | None = None
    final_lower: float | None = None
    trend: int | None = None

    for idx in range(n):
        atr_val = atr_values[idx]
        if atr_val is None:
            continue
        hl2 = (highs[idx] + lows[idx]) / 2.0
        basic_upper = hl2 + multiplier * atr_val
        basic_lower = hl2 - multiplier * atr_val

        if final_upper is None or final_lower is None or trend is None:
            final_upper = basic_upper
            final_lower = basic_lower
            trend = 1 if closes[idx] >= hl2 else -1
        else:
            prev_close = closes[idx - 1]
            final_upper = (
                basic_upper
                if (basic_upper < final_upper or prev_close > final_upper)
                else final_upper
            )
            final_lower = (
                basic_lower
                if (basic_lower > final_lower or prev_close < final_lower)
                else final_lower
            )
            if trend == 1:
                trend = -1 if closes[idx] < final_lower else 1
            else:
                trend = 1 if closes[idx] > final_upper else -1

        if trend == 1:
            up_series[idx] = final_lower
        else:
            down_series[idx] = final_upper

    return up_series, down_series


def _midpoint(highs: Sequence[float], lows: Sequence[float], start: int, end: int) -> float:
    return (max(highs[start : end + 1]) + min(lows[start : end + 1])) / 2.0


def ichimoku_overlay(
    times: Sequence[int],
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
    *,
    interval_seconds: int,
    tenkan_period: int = 9,
    kijun_period: int = 26,
    span_b_period: int = 52,
    displacement: int = 26,
) -> dict[str, list[dict[str, float | int]]]:
    """Tính các đường Ichimoku Kinko Hyo (9/26/52, dịch 26) chỉ để hiển thị.

    - ``tenkan`` (9 kỳ) và ``kijun`` (26 kỳ): vẽ tại thời điểm nến hiện tại.
    - ``senkou_a`` và ``senkou_b``: dịch tiến ``+displacement`` nến (kể cả phần mây tương lai).
    - ``chikou``: vẽ ``close[i]`` lùi ``displacement`` nến tại ``times[i - displacement]``;
      chỉ dùng quan sát trực quan, tuyệt đối không dùng làm tín hiệu quá khứ.
    """
    n = len(times)
    if not (len(highs) == len(lows) == len(closes) == n):
        raise ValueError("Độ dài times, highs, lows, closes phải bằng nhau.")
    if interval_seconds <= 0:
        raise ValueError("interval_seconds phải dương.")

    tenkan_pts: list[dict[str, float | int]] = []
    kijun_pts: list[dict[str, float | int]] = []
    senkou_a_pts: list[dict[str, float | int]] = []
    senkou_b_pts: list[dict[str, float | int]] = []
    chikou_pts: list[dict[str, float | int]] = []

    if n == 0:
        return {
            "tenkan": tenkan_pts,
            "kijun": kijun_pts,
            "senkou_a": senkou_a_pts,
            "senkou_b": senkou_b_pts,
            "chikou": chikou_pts,
        }

    last_time = times[-1]

    def _shifted_time(target_index: int) -> int:
        if target_index < n:
            return times[target_index]
        return last_time + (target_index - n + 1) * interval_seconds

    for idx in range(n):
        t_val: float | None = None
        k_val: float | None = None
        if idx >= tenkan_period - 1:
            t_val = _midpoint(highs, lows, idx - tenkan_period + 1, idx)
            tenkan_pts.append({"time": times[idx], "value": t_val})
        if idx >= kijun_period - 1:
            k_val = _midpoint(highs, lows, idx - kijun_period + 1, idx)
            kijun_pts.append({"time": times[idx], "value": k_val})
        if t_val is not None and k_val is not None:
            senkou_a_pts.append(
                {
                    "time": _shifted_time(idx + displacement),
                    "value": (t_val + k_val) / 2.0,
                }
            )
        if idx >= span_b_period - 1:
            sb_val = _midpoint(highs, lows, idx - span_b_period + 1, idx)
            senkou_b_pts.append(
                {
                    "time": _shifted_time(idx + displacement),
                    "value": sb_val,
                }
            )
        if idx >= displacement:
            chikou_pts.append({"time": times[idx - displacement], "value": closes[idx]})

    return {
        "tenkan": tenkan_pts,
        "kijun": kijun_pts,
        "senkou_a": senkou_a_pts,
        "senkou_b": senkou_b_pts,
        "chikou": chikou_pts,
    }
