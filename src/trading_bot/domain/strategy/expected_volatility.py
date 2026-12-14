"""SIG-9 (CRY-54): dải biến động dự kiến 4 giờ bằng bootstrap lợi suất lịch sử theo chế độ.

Nguyên tắc bắt buộc:
- Chỉ là thống kê phân vị độ lớn dao động có thể đi trong ``horizon_hours`` (mặc định 4 giờ)
  từ lợi suất lịch sử cùng chế độ biến động; **KHÔNG phải dự báo hướng**.
- **KHÔNG dùng làm điều kiện vào lệnh** (``used_in_entry_rules = False``).
- Hoàn toàn tất định (dùng ``random.Random(seed)`` cố định) và fail-closed khi thiếu mẫu.
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from typing import Any

SIG9_VOLATILITY_VERSION = "sig9-bootstrap-v1"
_MIN_TOTAL_RETURNS = 30
_MIN_REGIME_RETURNS = 20
_ROLLING_WINDOW = 20

_REGIME_LABELS = {
    "LOW_VOL": "Biến động thấp",
    "NORMAL_VOL": "Biến động trung bình",
    "HIGH_VOL": "Biến động cao",
    "ALL_HISTORY": "Toàn bộ lịch sử (mẫu chế độ ít)",
}

_DISCLAIMER_VI = (
    "Chỉ là dải biến động dự kiến (bootstrap lợi suất lịch sử theo chế độ) — "
    "KHÔNG phải dự báo hướng và KHÔNG dùng làm điều kiện vào lệnh."
)


def _quantile(sorted_vals: Sequence[float], q: float) -> float:
    n = len(sorted_vals)
    if n == 1:
        return sorted_vals[0]
    pos = (n - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _rolling_std(values: Sequence[float], window: int) -> list[float]:
    stds: list[float] = []
    for idx in range(len(values)):
        start = max(0, idx - window + 1)
        chunk = values[start : idx + 1]
        if len(chunk) < 2:
            stds.append(0.0)
            continue
        mean = sum(chunk) / len(chunk)
        var = sum((x - mean) ** 2 for x in chunk) / (len(chunk) - 1)
        stds.append(math.sqrt(max(0.0, var)))
    return stds


def _classify_regimes(stds: Sequence[float]) -> tuple[list[str], str]:
    valid = sorted(s for s in stds[1:] if s >= 0.0)
    if len(valid) < 6:
        return ["NORMAL_VOL"] * len(stds), "NORMAL_VOL"
    q33 = _quantile(valid, 1.0 / 3.0)
    q67 = _quantile(valid, 2.0 / 3.0)
    labels: list[str] = []
    for s in stds:
        if s <= q33:
            labels.append("LOW_VOL")
        elif s >= q67:
            labels.append("HIGH_VOL")
        else:
            labels.append("NORMAL_VOL")
    return labels, labels[-1]


def compute_expected_volatility_band(
    *,
    closes: Sequence[float],
    interval_seconds: int,
    horizon_hours: int = 4,
    n_bootstrap: int = 500,
    seed: int = 20261214,
) -> dict[str, Any]:
    """Ước lượng khoảng giá có thể đi trong ``horizon_hours`` bằng bootstrap theo chế độ."""
    base: dict[str, Any] = {
        "version": SIG9_VOLATILITY_VERSION,
        "horizon_hours": horizon_hours,
        "used_in_entry_rules": False,
        "is_directional_forecast": False,
        "disclaimer": _DISCLAIMER_VI,
    }
    if interval_seconds <= 0 or horizon_hours <= 0:
        return base | {
            "status": "INSUFFICIENT_DATA",
            "note": "Thông số khung thời gian không hợp lệ.",
        }
    if interval_seconds > horizon_hours * 3600:
        return base | {
            "status": "TIMEFRAME_TOO_WIDE",
            "note": (
                f"Khung nến ({interval_seconds // 3600}h) lớn hơn cửa sổ {horizon_hours} giờ; "
                "chuyển sang khung nhỏ hơn (1m–4h) để xem dải biến động 4 giờ."
            ),
        }

    returns: list[float] = []
    for idx in range(1, len(closes)):
        prev = float(closes[idx - 1])
        curr = float(closes[idx])
        if prev > 0.0 and curr > 0.0 and math.isfinite(prev) and math.isfinite(curr):
            returns.append((curr - prev) / prev)

    if len(returns) < _MIN_TOTAL_RETURNS or not closes or closes[-1] <= 0.0:
        return base | {
            "status": "INSUFFICIENT_DATA",
            "sample_count": len(returns),
            "note": (
                f"Chưa đủ dữ liệu nến đóng ({len(returns)}/{_MIN_TOTAL_RETURNS} lợi suất) "
                "để bootstrap dải biến động."
            ),
        }

    current_price = float(closes[-1])
    steps = max(1, round((horizon_hours * 3600) / interval_seconds))
    stds = _rolling_std(returns, _ROLLING_WINDOW)
    regimes, current_regime = _classify_regimes(stds)

    regime_pool = [ret for ret, reg in zip(returns, regimes, strict=True) if reg == current_regime]
    used_regime = current_regime
    if len(regime_pool) < _MIN_REGIME_RETURNS:
        regime_pool = returns
        used_regime = "ALL_HISTORY"

    rng = random.Random(seed)
    simulated_returns: list[float] = []
    pool_len = len(regime_pool)
    for _ in range(max(50, n_bootstrap)):
        acc = 1.0
        for _step in range(steps):
            acc *= 1.0 + regime_pool[rng.randrange(pool_len)]
        simulated_returns.append((acc - 1.0) * 100.0)
    simulated_returns.sort()

    p10 = _quantile(simulated_returns, 0.10)
    p25 = _quantile(simulated_returns, 0.25)
    p50 = _quantile(simulated_returns, 0.50)
    p75 = _quantile(simulated_returns, 0.75)
    p90 = _quantile(simulated_returns, 0.90)

    def _price_at(pct: float) -> float:
        return current_price * (1.0 + pct / 100.0)

    return base | {
        "status": "OK",
        "current_price": current_price,
        "steps": steps,
        "sample_count": len(regime_pool),
        "bootstrap_paths": max(50, n_bootstrap),
        "regime": used_regime,
        "regime_label": _REGIME_LABELS.get(used_regime, used_regime),
        "p10_pct": round(p10, 2),
        "p25_pct": round(p25, 2),
        "p50_pct": round(p50, 2),
        "p75_pct": round(p75, 2),
        "p90_pct": round(p90, 2),
        "expected_move_pct": round((p90 - p10) / 2.0, 2),
        "band_50_low": _price_at(p25),
        "band_50_high": _price_at(p75),
        "band_80_low": _price_at(p10),
        "band_80_high": _price_at(p90),
        "note": None,
    }
