"""Tính các chỉ báo thuần từ chuỗi giá đã được sắp theo thời gian.

Các hàm trả tuple có cùng độ dài đầu vào; phần chưa đủ dữ liệu được đánh dấu
bằng ``None``. Đầu vào phải là giá trị số hữu hạn, không chứa khoảng trống.
Việc kiểm tra nến đóng, dữ liệu cũ và thứ tự thời gian thuộc tầng gọi.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

FeatureSeries = tuple[float | None, ...]


def _period_value(period: int) -> int:
    if isinstance(period, bool) or not isinstance(period, int) or period <= 0:
        raise ValueError("period phải là số nguyên dương")
    return period


def _values(values: Sequence[float], name: str = "Dữ liệu") -> tuple[float, ...]:
    try:
        result = tuple(float(value) for value in values)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{name} phải chứa số hữu hạn") from error
    if not all(math.isfinite(value) for value in result):
        raise ValueError(f"{name} phải chứa số hữu hạn")
    return result


def _aligned(*series: Sequence[float]) -> tuple[tuple[float, ...], ...]:
    normalized = tuple(_values(values) for values in series)
    if any(len(values) != len(normalized[0]) for values in normalized[1:]):
        raise ValueError("Các chuỗi OHLC phải có cùng độ dài")
    return normalized


def sma(values: Sequence[float], period: int) -> FeatureSeries:
    """Tính SMA; seed là trung bình cửa sổ đầu tiên gồm đủ ``period`` mẫu."""
    window = _period_value(period)
    samples = _values(values)
    output: list[float | None] = [None] * len(samples)
    if len(samples) < window:
        return tuple(output)
    for index in range(window - 1, len(samples)):
        output[index] = math.fsum(samples[index - window + 1 : index + 1]) / window
    return tuple(output)


def ema(values: Sequence[float], period: int) -> FeatureSeries:
    """Tính EMA với alpha ``2/(period+1)`` và seed bằng SMA đầu tiên."""
    window = _period_value(period)
    samples = _values(values)
    output: list[float | None] = [None] * len(samples)
    if len(samples) < window:
        return tuple(output)
    current = math.fsum(samples[:window]) / window
    output[window - 1] = current
    alpha = 2.0 / (window + 1)
    for index in range(window, len(samples)):
        current = alpha * samples[index] + (1.0 - alpha) * current
        output[index] = current
    return tuple(output)


def true_range(
    high: Sequence[float], low: Sequence[float], close: Sequence[float]
) -> tuple[float, ...]:
    """Tính TR; nến đầu tiên dùng high-low vì chưa có close trước đó."""
    highs, lows, closes = _aligned(high, low, close)
    if any(bar_low > bar_high for bar_high, bar_low in zip(highs, lows, strict=True)):
        raise ValueError("Giá thấp không được lớn hơn giá cao")
    output: list[float] = []
    for index, (bar_high, bar_low) in enumerate(zip(highs, lows, strict=True)):
        if index == 0:
            output.append(bar_high - bar_low)
            continue
        previous_close = closes[index - 1]
        output.append(
            max(
                bar_high - bar_low,
                abs(bar_high - previous_close),
                abs(bar_low - previous_close),
            )
        )
    return tuple(output)


def atr(
    high: Sequence[float], low: Sequence[float], close: Sequence[float], period: int
) -> FeatureSeries:
    """Tính ATR theo Wilder: seed SMA của TR đầu tiên, sau đó dùng RMA."""
    window = _period_value(period)
    ranges = true_range(high, low, close)
    output: list[float | None] = [None] * len(ranges)
    if len(ranges) < window:
        return tuple(output)
    current = math.fsum(ranges[:window]) / window
    output[window - 1] = current
    for index in range(window, len(ranges)):
        current = ((window - 1) * current + ranges[index]) / window
        output[index] = current
    return tuple(output)


def atr_pct(
    high: Sequence[float], low: Sequence[float], close: Sequence[float], period: int
) -> FeatureSeries:
    """Tính ATR tương đối (`ATR / close`) bất biến theo quy mô giá tài sản."""
    closes = _values(close, "Giá đóng")
    atr_series = atr(high, low, closes, period)
    output: list[float | None] = []
    for atr_val, close_val in zip(atr_series, closes, strict=True):
        if atr_val is None or close_val <= 0.0:
            output.append(None)
        else:
            output.append(atr_val / close_val)
    return tuple(output)


def adx_dmi(
    high: Sequence[float], low: Sequence[float], close: Sequence[float], period: int
) -> tuple[FeatureSeries, FeatureSeries, FeatureSeries, FeatureSeries]:
    """Trả lần lượt +DI, -DI, DX và ADX theo công thức Wilder của dự án.

    +DI/-DI bắt đầu sau ``period`` biến động giá. ADX cần thêm ``period`` mẫu
    DX hoàn chỉnh; do đó điểm đầu tiên là chỉ số ``2*period-1``. Mọi RMA được
    seed bằng trung bình số học của ``period`` mẫu đầu tiên.
    """
    window = _period_value(period)
    highs, lows, closes = _aligned(high, low, close)
    average_ranges = atr(highs, lows, closes, window)
    length = len(highs)
    positive_di: list[float | None] = [None] * length
    negative_di: list[float | None] = [None] * length
    dx_values: list[float | None] = [None] * length
    adx_values: list[float | None] = [None] * length
    if length <= window:
        return tuple(positive_di), tuple(negative_di), tuple(dx_values), tuple(adx_values)

    positive_dm = [0.0] * length
    negative_dm = [0.0] * length
    for index in range(1, length):
        upward_move = highs[index] - highs[index - 1]
        downward_move = lows[index - 1] - lows[index]
        if upward_move > downward_move and upward_move > 0.0:
            positive_dm[index] = upward_move
        elif downward_move > upward_move and downward_move > 0.0:
            negative_dm[index] = downward_move

    smoothed_positive = math.fsum(positive_dm[1 : window + 1]) / window
    smoothed_negative = math.fsum(negative_dm[1 : window + 1]) / window
    for index in range(window, length):
        if index > window:
            smoothed_positive = ((window - 1) * smoothed_positive + positive_dm[index]) / window
            smoothed_negative = ((window - 1) * smoothed_negative + negative_dm[index]) / window

        average_range = average_ranges[index]
        if average_range is None or average_range == 0.0:
            positive = 0.0
            negative = 0.0
        else:
            positive = 100.0 * smoothed_positive / average_range
            negative = 100.0 * smoothed_negative / average_range
        positive_di[index] = positive
        negative_di[index] = negative
        directional_sum = positive + negative
        dx_values[index] = (
            100.0 * abs(positive - negative) / directional_sum if directional_sum > 0.0 else 0.0
        )

    first_adx_index = 2 * window - 1
    if length <= first_adx_index:
        return tuple(positive_di), tuple(negative_di), tuple(dx_values), tuple(adx_values)

    initial_dx = [value for value in dx_values[window : first_adx_index + 1] if value is not None]
    current_adx = math.fsum(initial_dx) / window
    adx_values[first_adx_index] = current_adx
    for index in range(first_adx_index + 1, length):
        current_dx = dx_values[index]
        assert current_dx is not None
        current_adx = ((window - 1) * current_adx + current_dx) / window
        adx_values[index] = current_adx
    return tuple(positive_di), tuple(negative_di), tuple(dx_values), tuple(adx_values)


def rsi(close: Sequence[float], period: int) -> FeatureSeries:
    """Tính RSI Wilder; cần ``period`` biến động và flat window trả về 50."""
    window = _period_value(period)
    prices = _values(close, "Giá đóng cửa")
    output: list[float | None] = [None] * len(prices)
    if len(prices) <= window:
        return tuple(output)

    changes = tuple(prices[index] - prices[index - 1] for index in range(1, len(prices)))
    gains = tuple(max(change, 0.0) for change in changes)
    losses = tuple(max(-change, 0.0) for change in changes)
    average_gain = math.fsum(gains[:window]) / window
    average_loss = math.fsum(losses[:window]) / window

    def value(gain: float, loss: float) -> float:
        if gain == 0.0 and loss == 0.0:
            return 50.0
        if loss == 0.0:
            return 100.0
        if gain == 0.0:
            return 0.0
        relative_strength = gain / loss
        return 100.0 - 100.0 / (1.0 + relative_strength)

    output[window] = value(average_gain, average_loss)
    for change_index in range(window, len(changes)):
        average_gain = ((window - 1) * average_gain + gains[change_index]) / window
        average_loss = ((window - 1) * average_loss + losses[change_index]) / window
        output[change_index + 1] = value(average_gain, average_loss)
    return tuple(output)


def realized_volatility(close: Sequence[float], period: int) -> FeatureSeries:
    """Tính độ biến động thực hiện mỗi nến: căn bậc hai trung bình ``r²``.

    Lợi suất là log-return giữa hai giá đóng cửa liên tiếp; cần đủ ``period``
    lợi suất nên warm-up có độ dài ``period`` giá. Hàm không annualize kết quả.
    """
    window = _period_value(period)
    prices = _values(close, "Giá đóng cửa")
    if any(price <= 0.0 for price in prices):
        raise ValueError("Giá đóng cửa phải lớn hơn 0 để tính log-return")
    returns = tuple(
        math.log(prices[index]) - math.log(prices[index - 1]) for index in range(1, len(prices))
    )
    output: list[float | None] = [None] * len(prices)
    for index in range(window, len(prices)):
        sample = returns[index - window : index]
        output[index] = math.sqrt(math.fsum(value * value for value in sample) / window)
    return tuple(output)


def efficiency_ratio(close: Sequence[float], period: int) -> FeatureSeries:
    """Tính ER bằng dịch chuyển ròng chia tổng độ dài đường đi trong cửa sổ."""
    window = _period_value(period)
    prices = _values(close, "Giá đóng cửa")
    output: list[float | None] = [None] * len(prices)
    for index in range(window, len(prices)):
        net_change = abs(prices[index] - prices[index - window])
        path_length = math.fsum(
            abs(prices[position] - prices[position - 1])
            for position in range(index - window + 1, index + 1)
        )
        output[index] = net_change / path_length if path_length > 0.0 else 0.0
    return tuple(output)


def bollinger_bands(
    close: Sequence[float], period: int = 20, deviations: float = 2.0
) -> tuple[FeatureSeries, FeatureSeries, FeatureSeries]:
    """Trả middle, upper, lower; độ lệch chuẩn dùng ddof=0 (population)."""
    window = _period_value(period)
    width = float(deviations)
    if not math.isfinite(width) or width < 0.0:
        raise ValueError("Độ lệch phải là số hữu hạn không âm")
    prices = _values(close, "Giá đóng cửa")
    middle: list[float | None] = [None] * len(prices)
    upper: list[float | None] = [None] * len(prices)
    lower: list[float | None] = [None] * len(prices)
    for index in range(window - 1, len(prices)):
        sample = prices[index - window + 1 : index + 1]
        mean = math.fsum(sample) / window
        standard_deviation = math.sqrt(math.fsum((value - mean) ** 2 for value in sample) / window)
        middle[index] = mean
        upper[index] = mean + width * standard_deviation
        lower[index] = mean - width * standard_deviation
    return tuple(middle), tuple(upper), tuple(lower)


def zscore(values: Sequence[float], window: int, *, inclusive: bool = False) -> FeatureSeries:
    """Chuẩn hóa mẫu theo ``window`` mẫu.

    Nếu ``inclusive=False`` (mặc định): chuẩn hóa mẫu hiện tại theo ``window``
    mẫu trước đó (không gồm hiện tại). Cần ``window + 1`` mẫu để có kết quả đầu tiên.
    Nếu ``inclusive=True``: chuẩn hóa mẫu hiện tại trong cửa sổ ``window`` mẫu
    kết thúc tại mẫu hiện tại (gồm hiện tại). Cần ``window`` mẫu để có kết quả đầu tiên.

    Dùng độ lệch chuẩn population (ddof=0). Cửa sổ lịch sử có phương sai bằng 0
    được đánh dấu ``None`` để caller không diễn giải thành một tín hiệu hợp lệ.
    """
    lookback = _period_value(window)
    samples = _values(values)
    output: list[float | None] = [None] * len(samples)
    if inclusive:
        for index in range(lookback - 1, len(samples)):
            history = samples[index - lookback + 1 : index + 1]
            mean = math.fsum(history) / lookback
            standard_deviation = math.sqrt(
                math.fsum((value - mean) ** 2 for value in history) / lookback
            )
            if standard_deviation == 0.0:
                continue
            output[index] = (samples[index] - mean) / standard_deviation
    else:
        for index in range(lookback, len(samples)):
            history = samples[index - lookback : index]
            mean = math.fsum(history) / lookback
            standard_deviation = math.sqrt(
                math.fsum((value - mean) ** 2 for value in history) / lookback
            )
            if standard_deviation == 0.0:
                continue
            output[index] = (samples[index] - mean) / standard_deviation
    return tuple(output)


def zscore_inclusive(values: Sequence[float], window: int) -> FeatureSeries:
    """Chuẩn hóa mẫu hiện tại trong cửa sổ ``window`` mẫu bao gồm cả mẫu hiện tại."""
    return zscore(values, window, inclusive=True)


def macd(
    close: Sequence[float], fast: int = 12, slow: int = 26, signal: int = 9
) -> tuple[FeatureSeries, FeatureSeries, FeatureSeries]:
    """Tính MACD = EMA(fast) − EMA(slow), đường tín hiệu EMA(signal) của MACD và histogram.

    Đường tín hiệu bắt đầu từ mẫu MACD đầu tiên có giá trị (seed SMA như ``ema``), nên các
    mẫu chưa đủ dữ liệu là ``None``. Cần ``slow + signal − 1`` mẫu để có histogram đầu tiên.
    """
    if _period_value(fast) >= _period_value(slow):
        raise ValueError("fast phải nhỏ hơn slow")
    _period_value(signal)
    fast_line = ema(close, fast)
    slow_line = ema(close, slow)
    macd_line: list[float | None] = [
        None if f is None or s is None else f - s for f, s in zip(fast_line, slow_line, strict=True)
    ]
    start = next((i for i, value in enumerate(macd_line) if value is not None), len(macd_line))
    tail = [value for value in macd_line[start:] if value is not None]
    signal_tail = ema(tail, signal) if tail else ()
    padding: list[float | None] = [None] * start
    signal_line: list[float | None] = padding + list(signal_tail)
    histogram: list[float | None] = [
        None if m is None or s is None else m - s
        for m, s in zip(macd_line, signal_line, strict=True)
    ]
    return tuple(macd_line), tuple(signal_line), tuple(histogram)


def vwap(price: Sequence[float], volume: Sequence[float]) -> FeatureSeries:
    """Tính VWAP tích lũy cho đúng một session được truyền vào.

    Hàm không tự xác định/mở phiên: caller phải chia dữ liệu theo session UTC
    và chỉ truyền giá/volume đã sẵn sàng. Mẫu trước khi có volume dương là None.
    """
    prices, volumes = _aligned(price, volume)
    if any(value < 0.0 for value in volumes):
        raise ValueError("Khối lượng không được âm")
    total_volume = 0.0
    weighted_price = 0.0
    output: list[float | None] = []
    for sample_price, sample_volume in zip(prices, volumes, strict=True):
        total_volume += sample_volume
        weighted_price += sample_price * sample_volume
        output.append(weighted_price / total_volume if total_volume > 0.0 else None)
    return tuple(output)


def obv(close: Sequence[float], volume: Sequence[float]) -> FeatureSeries:
    """Tính OBV (On-Balance Volume) tích lũy nhân quả trên chuỗi nến đóng.

    Quy ước seed tại nến đầu tiên ``obv[0] = 0.0`` (chưa có nến trước để so hướng).
    Với ``i >= 1``: cộng ``volume[i]`` khi ``close[i] > close[i-1]``, trừ ``volume[i]``
    khi ``close[i] < close[i-1]``, giữ nguyên khi giá đóng bằng nhau.
    """
    closes, volumes = _aligned(close, volume)
    if any(value < 0.0 for value in volumes):
        raise ValueError("Khối lượng không được âm")
    if not closes:
        return ()
    total = 0.0
    output: list[float | None] = [0.0]
    for index in range(1, len(closes)):
        if closes[index] > closes[index - 1]:
            total += volumes[index]
        elif closes[index] < closes[index - 1]:
            total -= volumes[index]
        output.append(total)
    return tuple(output)


HURST_DFA_FORMULA_VERSION = "ind5-hurst-dfa-v1"


def _dfa_window_scales(window: int, min_box: int, max_box: int | None) -> tuple[int, ...]:
    upper = max_box if max_box is not None else max(min_box + 2, window // 4)
    upper = min(upper, window // 2)
    if upper < min_box + 2:
        raise ValueError("Cửa sổ DFA quá ngắn so với kích thước hộp tối thiểu.")
    scales: list[int] = []
    # Dãy log-spaced duy nhất để tránh nặng trọng số ở các hộp lớn.
    steps = 10
    ratio = (upper / min_box) ** (1.0 / (steps - 1))
    for i in range(steps):
        size = int(round(min_box * (ratio**i)))
        if min_box <= size <= upper and (not scales or size > scales[-1]):
            scales.append(size)
    if len(scales) < 3:
        scales = sorted({min_box, (min_box + upper) // 2, upper})
    return tuple(scales)


def _dfa_exponent(returns_window: Sequence[float], scales: Sequence[int]) -> float:
    n = len(returns_window)
    mean_r = math.fsum(returns_window) / n
    profile: list[float] = []
    acc = 0.0
    for val in returns_window:
        acc += val - mean_r
        profile.append(acc)

    log_s: list[float] = []
    log_f: list[float] = []
    for box in scales:
        num_boxes = n // box
        if num_boxes < 2:
            continue
        x_mean = (box - 1) / 2.0
        sxx = box * (box * box - 1) / 12.0
        total_sq = 0.0
        for b_idx in range(num_boxes):
            seg = profile[b_idx * box : (b_idx + 1) * box]
            y_mean = math.fsum(seg) / box
            sxy = math.fsum((j - x_mean) * (y - y_mean) for j, y in enumerate(seg))
            slope = sxy / sxx
            intercept = y_mean - slope * x_mean
            total_sq += math.fsum((y - (slope * j + intercept)) ** 2 for j, y in enumerate(seg))
        rms = math.sqrt(total_sq / (num_boxes * box))
        if rms > 1e-15:
            log_s.append(math.log(box))
            log_f.append(math.log(rms))

    if len(log_s) < 2:
        return 0.5
    mx = math.fsum(log_s) / len(log_s)
    my = math.fsum(log_f) / len(log_f)
    denom = math.fsum((x - mx) ** 2 for x in log_s)
    if denom <= 0.0:
        return 0.5
    numer = math.fsum((x - mx) * (y - my) for x, y in zip(log_s, log_f, strict=True))
    return numer / denom


def hurst_dfa(
    close: Sequence[float],
    period: int = 100,
    *,
    min_box: int = 4,
    max_box: int | None = None,
) -> FeatureSeries:
    """Tính chỉ số Hurst bằng Detrended Fluctuation Analysis (DFA bậc 1) trên log-return.

    Khắc phục độ chệch mẫu nhỏ của R/S truyền thống (Peng et al., 1994). Cần tối thiểu
    ``period >= 16`` lợi suất (tương ứng ``period + 1`` giá đóng cửa) để đủ các kích
    thước hộp ``[min_box, period // 4]``. Dùng làm đặc trưng bổ sung cho ``ER40`` của
    H06 (``H < 0.5``: hồi quy trung bình; ``H ~ 0.5``: bước ngẫu nhiên; ``H > 0.5``: bám xu hướng).
    """
    if period < 16:
        raise ValueError("period của hurst_dfa phải >= 16 để đủ hộp DFA.")
    if min_box < 4:
        raise ValueError("min_box của hurst_dfa phải >= 4.")
    prices = _values(close, "Giá đóng cửa")
    if any(price <= 0.0 for price in prices):
        raise ValueError("Giá đóng cửa phải lớn hơn 0 để tính log-return.")

    scales = _dfa_window_scales(period, min_box, max_box)
    returns = tuple(
        math.log(prices[index]) - math.log(prices[index - 1]) for index in range(1, len(prices))
    )
    output: list[float | None] = [None] * len(prices)
    for index in range(period, len(prices)):
        sample = returns[index - period : index]
        output[index] = _dfa_exponent(sample, scales)
    return tuple(output)
