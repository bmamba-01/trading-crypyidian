"""Mô hình Gaussian HMM lọc nhân quả cho Xác suất chế độ thị trường (MI-5 / CRY-79).

Module thuần (pure Python + stdlib math), không truy cập mạng, DB hay đồng hồ hệ thống.
Bắt buộc:
- Chỉ dùng thuật toán Forward lọc nhân quả P(s_t | x_{1..t}), tuyệt đối không dùng
  smoothing toàn chuỗi hay Viterbi toàn chuỗi để tránh lookahead.
- Tham số mô hình tại thời điểm t chỉ fit trên cửa sổ quá khứ [t - window, t - 1].
- Cổng hiển thị theo Guo et al. (2017): chỉ hiển thị xác suất phần trăm khi đã đạt
  hiệu chuẩn (reliability diagram hợp lệ, đủ mẫu và ECE <= max_ece); khi chưa hiệu
  chuẩn chỉ hiển thị hạng định tính ("cao" / "trung bình" / "thấp").
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from trading_bot.domain.market.models import OHLCVBar

HMM_REGIME_MODEL_VERSION = "mi5-hmm-v1"
DISPLAY_TITLE_VI = "Xác suất chế độ thị trường"
REGIME_STATES: tuple[str, ...] = ("TREND", "RANGE", "HIGH_VOLATILITY")
REGIME_LABELS_VI: Mapping[str, str] = MappingProxyType(
    {
        "TREND": "Xu hướng",
        "RANGE": "Đi ngang",
        "HIGH_VOLATILITY": "Biến động mạnh",
    }
)
_LOG_2PI = math.log(2.0 * math.pi)


@dataclass(frozen=True, slots=True)
class HMMRegimeSettings:
    """Cấu hình mô hình Gaussian HMM và cổng hiệu chuẩn MI-5."""

    vol_window: int = 14
    er_window: int = 14
    rolling_window: int = 120
    min_fit_bars: int = 60
    refit_every_bars: int = 12
    em_iters: int = 5
    min_variance: float = 1e-8
    calibration_bins: int = 5
    min_calibration_samples: int = 30
    max_ece: float = 0.15
    calibration_window: int = 120


@dataclass(frozen=True, slots=True)
class GaussianHMMParams:
    """Tham số Gaussian HMM cổ điển với hiệp phương sai đường chéo."""

    states: tuple[str, ...]
    initial_probs: tuple[float, ...]
    transition_matrix: tuple[tuple[float, ...], ...]
    means: tuple[tuple[float, ...], ...]
    variances: tuple[tuple[float, ...], ...]


@dataclass(frozen=True, slots=True)
class ReliabilityBin:
    """Một bin trong biểu đồ độ tin cậy (Reliability Diagram)."""

    bin_index: int
    lower: float
    upper: float
    mid_confidence: float
    avg_confidence: float
    observed_accuracy: float
    count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "bin_index": self.bin_index,
            "lower": round(self.lower, 4),
            "upper": round(self.upper, 4),
            "mid_confidence": round(self.mid_confidence, 4),
            "avg_confidence": round(self.avg_confidence, 4),
            "observed_accuracy": round(self.observed_accuracy, 4),
            "count": self.count,
        }


@dataclass(frozen=True, slots=True)
class CalibrationReport:
    """Kết quả kiểm định hiệu chuẩn theo Guo et al. (2017)."""

    is_calibrated: bool
    status_vi: str
    sample_count: int
    brier_score: float | None
    expected_calibration_error: float | None
    reliability_diagram: tuple[ReliabilityBin, ...]
    reason_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "is_calibrated": self.is_calibrated,
            "status_vi": self.status_vi,
            "sample_count": self.sample_count,
            "brier_score": (round(self.brier_score, 6) if self.brier_score is not None else None),
            "expected_calibration_error": (
                round(self.expected_calibration_error, 6)
                if self.expected_calibration_error is not None
                else None
            ),
            "reliability_diagram": [b.to_dict() for b in self.reliability_diagram],
            "reason_code": self.reason_code,
        }


@dataclass(frozen=True, slots=True)
class HMMRegimePoint:
    """Kết quả lọc nhân quả và hiển thị tại một thời điểm t."""

    index: int
    filtered_probabilities: Mapping[str, float]
    dominant_state: str
    dominant_label_vi: str
    tiers: Mapping[str, str]
    calibration: CalibrationReport
    display_probabilities: Mapping[str, int] | None
    display_summary_vi: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "filtered_probabilities": {
                k: round(v, 6) for k, v in self.filtered_probabilities.items()
            },
            "dominant_state": self.dominant_state,
            "dominant_label_vi": self.dominant_label_vi,
            "tiers": dict(self.tiers),
            "calibration": self.calibration.to_dict(),
            "display_probabilities": (
                dict(self.display_probabilities) if self.display_probabilities is not None else None
            ),
            "display_summary_vi": self.display_summary_vi,
        }


@dataclass(frozen=True, slots=True)
class HMMRegimeAssessment:
    """Đánh giá tổng thể chuỗi xác suất chế độ thị trường."""

    model_version: str
    display_title_vi: str
    status: str
    reason_code: str
    bar_count: int
    latest: HMMRegimePoint | None
    history: tuple[HMMRegimePoint, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_version": self.model_version,
            "display_title_vi": self.display_title_vi,
            "assessment_status": self.status,
            "reason_code": self.reason_code,
            "bar_count": self.bar_count,
            "latest": self.latest.to_dict() if self.latest is not None else None,
        }


def _bar_ohlc(bar: OHLCVBar | Mapping[str, Any]) -> tuple[float, float, float]:
    if isinstance(bar, OHLCVBar):
        return float(bar.high), float(bar.low), float(bar.close)
    return float(bar["high"]), float(bar["low"]), float(bar["close"])


def _quantile(sorted_vals: Sequence[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = q * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    w = pos - lo
    return sorted_vals[lo] * (1.0 - w) + sorted_vals[hi] * w


def extract_regime_features(
    bars: Sequence[OHLCVBar | Mapping[str, Any]],
    *,
    vol_window: int = 14,
    er_window: int = 14,
) -> list[tuple[float, float, float, float] | None]:
    """Trích xuất chuỗi đặc trưng nhân quả từ nến đóng:
    (abs_log_return, realized_vol, efficiency_ratio, normalized_range).
    """
    n = len(bars)
    if n == 0:
        return []

    highs: list[float] = []
    lows: list[float] = []
    closes: list[float] = []
    for bar in bars:
        high_val, low_val, close_val = _bar_ohlc(bar)
        highs.append(high_val)
        lows.append(low_val)
        closes.append(close_val)

    log_returns: list[float | None] = [None] * n
    for i in range(1, n):
        if closes[i - 1] > 0.0 and closes[i] > 0.0:
            val = math.log(closes[i] / closes[i - 1])
            if math.isfinite(val):
                log_returns[i] = val

    features: list[tuple[float, float, float, float] | None] = [None] * n
    warmup = max(vol_window, er_window)
    for t in range(warmup, n):
        lr = log_returns[t]
        c_t = closes[t]
        if lr is None or c_t <= 0.0 or not (math.isfinite(highs[t]) and math.isfinite(lows[t])):
            continue

        window_lrs = log_returns[t - vol_window + 1 : t + 1]
        if any(v is None for v in window_lrs):
            continue
        valid_lrs = [float(v) for v in window_lrs if v is not None]
        mean_lr = math.fsum(valid_lrs) / len(valid_lrs)
        var_lr = math.fsum((v - mean_lr) ** 2 for v in valid_lrs) / max(1, len(valid_lrs) - 1)
        rv = math.sqrt(max(0.0, var_lr))

        net_change = abs(closes[t] - closes[t - er_window])
        total_path = math.fsum(
            abs(closes[k] - closes[k - 1]) for k in range(t - er_window + 1, t + 1)
        )
        er = (net_change / total_path) if total_path > 0.0 else 0.0
        norm_range = max(0.0, (highs[t] - lows[t]) / c_t)

        features[t] = (abs(lr), rv, er, norm_range)
    return features


def _gaussian_log_pdf(
    obs: Sequence[float],
    mean: Sequence[float],
    variance: Sequence[float],
) -> float:
    total = 0.0
    for x, m, v in zip(obs, mean, variance, strict=True):
        safe_v = max(v, 1e-12)
        diff = x - m
        total += -0.5 * (_LOG_2PI + math.log(safe_v) + (diff * diff) / safe_v)
    return total


def _log_sum_exp_normalize(log_weights: Sequence[float]) -> tuple[float, ...]:
    max_lw = max(log_weights)
    if not math.isfinite(max_lw):
        n = len(log_weights)
        return tuple(1.0 / n for _ in range(n))
    exps = [math.exp(lw - max_lw) for lw in log_weights]
    denom = math.fsum(exps)
    if denom <= 0.0 or not math.isfinite(denom):
        n = len(log_weights)
        return tuple(1.0 / n for _ in range(n))
    return tuple(v / denom for v in exps)


def forward_filter_step(
    prev_probs: Sequence[float],
    obs: Sequence[float],
    params: GaussianHMMParams,
) -> tuple[float, ...]:
    """Thực hiện đúng 1 bước lọc Forward nhân quả P(s_t | x_{1..t})."""
    k = len(params.states)
    log_posteriors: list[float] = []
    for j in range(k):
        pred_j = math.fsum(prev_probs[i] * params.transition_matrix[i][j] for i in range(k))
        log_pred = math.log(max(pred_j, 1e-300))
        log_emit = _gaussian_log_pdf(obs, params.means[j], params.variances[j])
        log_posteriors.append(log_pred + log_emit)
    return _log_sum_exp_normalize(log_posteriors)


def _classify_point_against_thresholds(
    obs: tuple[float, float, float, float],
    vol_q75: float,
    range_q80: float,
    er_q60: float,
) -> int:
    _, rv, er, norm_range = obs
    if rv >= vol_q75 or norm_range >= range_q80:
        return 2  # HIGH_VOLATILITY
    if er >= er_q60:
        return 0  # TREND
    return 1  # RANGE


def _window_thresholds(
    window: Sequence[tuple[float, float, float, float]],
) -> tuple[float, float, float]:
    rvs = sorted(x[1] for x in window)
    ers = sorted(x[2] for x in window)
    ranges = sorted(x[3] for x in window)
    return _quantile(rvs, 0.75), _quantile(ranges, 0.80), _quantile(ers, 0.60)


def fit_gaussian_hmm_causal(
    feature_window: Sequence[tuple[float, float, float, float]],
    *,
    em_iters: int = 5,
    min_variance: float = 1e-8,
) -> GaussianHMMParams:
    """Fit tham số Gaussian HMM trên cửa sổ quá khứ với neo ngữ nghĩa chống label switching."""
    n = len(feature_window)
    k = len(REGIME_STATES)
    d = 4
    if n == 0:
        raise ValueError("feature_window không được rỗng")

    vol_q75, range_q80, er_q60 = _window_thresholds(feature_window)
    labels = [
        _classify_point_against_thresholds(x, vol_q75, range_q80, er_q60) for x in feature_window
    ]

    # Thống kê toàn cục để fallback khi một cụm có ít mẫu
    global_mean = [math.fsum(x[dim] for x in feature_window) / n for dim in range(d)]
    global_var = [
        max(
            min_variance,
            math.fsum((x[dim] - global_mean[dim]) ** 2 for x in feature_window) / max(1, n),
        )
        for dim in range(d)
    ]

    prior_means: list[list[float]] = []
    prior_vars: list[list[float]] = []
    counts = [0] * k
    for state_idx in range(k):
        pts = [x for x, lbl in zip(feature_window, labels, strict=True) if lbl == state_idx]
        counts[state_idx] = len(pts)
        if not pts:
            prior_means.append(list(global_mean))
            prior_vars.append(list(global_var))
        else:
            m = [math.fsum(p[dim] for p in pts) / len(pts) for dim in range(d)]
            v = [
                max(
                    min_variance,
                    math.fsum((p[dim] - m[dim]) ** 2 for p in pts) / max(1, len(pts)),
                )
                for dim in range(d)
            ]
            prior_means.append(m)
            prior_vars.append(v)

    # Ma trận chuyển tiếp khởi tạo với Dirichlet prior (bền vững trạng thái)
    trans_counts: list[list[float]] = [[4.0 if i == j else 0.5 for j in range(k)] for i in range(k)]
    for t in range(1, n):
        trans_counts[labels[t - 1]][labels[t]] += 1.0
    trans = [tuple(c / math.fsum(row) for c in row) for row in trans_counts]

    init_counts = [1.0 + counts[s] for s in range(k)]
    init_total = math.fsum(init_counts)
    init_probs = tuple(c / init_total for c in init_counts)

    means = [list(m) for m in prior_means]
    variances = [list(v) for v in prior_vars]

    # Tinh chỉnh EM nội bộ trên cửa sổ quá khứ (có neo prior để tránh label switching)
    prior_weight = 5.0
    for _ in range(max(0, em_iters)):
        params_cur = GaussianHMMParams(
            states=REGIME_STATES,
            initial_probs=init_probs,
            transition_matrix=tuple(trans),
            means=tuple(tuple(m) for m in means),
            variances=tuple(tuple(v) for v in variances),
        )
        # Lọc tiến và hậu nghiệm từng bước trong cửa sổ quá khứ
        alphas: list[tuple[float, ...]] = []
        p_t = forward_filter_step(init_probs, feature_window[0], params_cur)
        alphas.append(p_t)
        for t in range(1, n):
            p_t = forward_filter_step(p_t, feature_window[t], params_cur)
            alphas.append(p_t)

        new_means: list[list[float]] = []
        new_vars: list[list[float]] = []
        for s in range(k):
            gamma_sum = math.fsum(alphas[t][s] for t in range(n))
            denom = gamma_sum + prior_weight
            m_s = [
                (
                    math.fsum(alphas[t][s] * feature_window[t][dim] for t in range(n))
                    + prior_weight * prior_means[s][dim]
                )
                / denom
                for dim in range(d)
            ]
            v_s = [
                max(
                    min_variance,
                    (
                        math.fsum(
                            alphas[t][s] * ((feature_window[t][dim] - m_s[dim]) ** 2)
                            for t in range(n)
                        )
                        + prior_weight * prior_vars[s][dim]
                    )
                    / denom,
                )
                for dim in range(d)
            ]
            new_means.append(m_s)
            new_vars.append(v_s)
        means = new_means
        variances = new_vars

    return GaussianHMMParams(
        states=REGIME_STATES,
        initial_probs=init_probs,
        transition_matrix=tuple(trans),
        means=tuple(tuple(m) for m in means),
        variances=tuple(tuple(v) for v in variances),
    )


def compute_reliability_diagram(
    predictions: Sequence[Mapping[str, float]],
    actual_labels: Sequence[str],
    *,
    num_bins: int = 5,
    min_samples: int = 30,
    max_ece: float = 0.15,
) -> CalibrationReport:
    """Tính Brier score, ECE và Reliability Diagram theo Guo et al. (2017)."""
    if len(predictions) != len(actual_labels):
        raise ValueError("predictions và actual_labels phải có cùng độ dài")
    n = len(predictions)
    if n == 0:
        return CalibrationReport(
            is_calibrated=False,
            status_vi="Chưa hiệu chuẩn",
            sample_count=0,
            brier_score=None,
            expected_calibration_error=None,
            reliability_diagram=(),
            reason_code="CALIBRATION_NO_SAMPLES",
        )

    brier_sum = 0.0
    bin_confs: list[list[float]] = [[] for _ in range(num_bins)]
    bin_accs: list[list[float]] = [[] for _ in range(num_bins)]

    for probs, actual in zip(predictions, actual_labels, strict=True):
        brier_sum += math.fsum(
            (probs.get(state, 0.0) - (1.0 if state == actual else 0.0)) ** 2
            for state in REGIME_STATES
        )
        pred_state = max(REGIME_STATES, key=lambda s: probs.get(s, 0.0))
        conf = max(0.0, min(1.0, float(probs.get(pred_state, 0.0))))
        acc = 1.0 if pred_state == actual else 0.0
        bin_idx = min(num_bins - 1, int(conf * num_bins))
        bin_confs[bin_idx].append(conf)
        bin_accs[bin_idx].append(acc)

    brier_score = brier_sum / n
    ece = 0.0
    bins: list[ReliabilityBin] = []
    width = 1.0 / num_bins
    for m in range(num_bins):
        lower = m * width
        upper = (m + 1) * width
        mid = (lower + upper) * 0.5
        count = len(bin_confs[m])
        if count > 0:
            avg_conf = math.fsum(bin_confs[m]) / count
            obs_acc = math.fsum(bin_accs[m]) / count
            ece += (count / n) * abs(obs_acc - avg_conf)
        else:
            avg_conf = 0.0
            obs_acc = 0.0
        bins.append(
            ReliabilityBin(
                bin_index=m,
                lower=lower,
                upper=upper,
                mid_confidence=mid,
                avg_confidence=avg_conf,
                observed_accuracy=obs_acc,
                count=count,
            )
        )

    if n < min_samples:
        return CalibrationReport(
            is_calibrated=False,
            status_vi="Chưa hiệu chuẩn",
            sample_count=n,
            brier_score=brier_score,
            expected_calibration_error=ece,
            reliability_diagram=tuple(bins),
            reason_code="CALIBRATION_INSUFFICIENT_SAMPLES",
        )

    if ece > max_ece:
        return CalibrationReport(
            is_calibrated=False,
            status_vi="Chưa hiệu chuẩn",
            sample_count=n,
            brier_score=brier_score,
            expected_calibration_error=ece,
            reliability_diagram=tuple(bins),
            reason_code="CALIBRATION_ECE_ABOVE_THRESHOLD",
        )

    return CalibrationReport(
        is_calibrated=True,
        status_vi="Đã hiệu chuẩn",
        sample_count=n,
        brier_score=brier_score,
        expected_calibration_error=ece,
        reliability_diagram=tuple(bins),
        reason_code="CALIBRATION_OK",
    )


def _tier_for_prob(prob: float) -> str:
    if prob >= 0.55:
        return "cao"
    if prob >= 0.25:
        return "trung bình"
    return "thấp"


def _round_percentages_to_100(probs: Mapping[str, float]) -> dict[str, int]:
    """Làm tròn xác suất về số nguyên sao cho tổng bằng đúng 100 (largest-remainder)."""
    scaled = {s: max(0.0, probs[s]) * 100.0 for s in REGIME_STATES}
    floors = {s: int(math.floor(scaled[s])) for s in REGIME_STATES}
    remainder = 100 - sum(floors.values())
    order = sorted(REGIME_STATES, key=lambda s: scaled[s] - floors[s], reverse=True)
    for s in order[: max(0, remainder)]:
        floors[s] += 1
    return floors


def assess_hmm_regime_series(
    bars: Sequence[OHLCVBar | Mapping[str, Any]],
    settings: HMMRegimeSettings | None = None,
) -> HMMRegimeAssessment:
    """Chạy lọc nhân quả HMM theo cửa sổ trượt trên chuỗi nến đóng."""
    cfg = settings or HMMRegimeSettings()
    features = extract_regime_features(bars, vol_window=cfg.vol_window, er_window=cfg.er_window)
    valid_indices = [idx for idx, feat in enumerate(features) if feat is not None]
    if len(valid_indices) <= cfg.min_fit_bars:
        return HMMRegimeAssessment(
            model_version=HMM_REGIME_MODEL_VERSION,
            display_title_vi=DISPLAY_TITLE_VI,
            status="INSUFFICIENT_DATA",
            reason_code="INSUFFICIENT_BARS_FOR_ROLLING_FIT",
            bar_count=len(bars),
            latest=None,
            history=(),
        )

    history_points: list[HMMRegimePoint] = []
    oos_preds: list[dict[str, float]] = []
    oos_actuals: list[str] = []

    current_params: GaussianHMMParams | None = None
    last_fit_pos: int | None = None
    prev_probs: tuple[float, ...] | None = None

    # Duyệt tuần tự theo thời gian tăng dần: tại vị trí pos trong valid_indices,
    # tham số chỉ fit trên các điểm valid ở [max(0, pos - rolling_window) .. pos - 1].
    for pos in range(cfg.min_fit_bars, len(valid_indices)):
        bar_idx = valid_indices[pos]
        obs = features[bar_idx]
        assert obs is not None

        past_start = max(0, pos - cfg.rolling_window)
        past_window = [features[valid_indices[j]] for j in range(past_start, pos)]
        past_feats = [x for x in past_window if x is not None]

        if (
            current_params is None
            or last_fit_pos is None
            or (pos - last_fit_pos) >= cfg.refit_every_bars
        ):
            current_params = fit_gaussian_hmm_causal(
                past_feats,
                em_iters=cfg.em_iters,
                min_variance=cfg.min_variance,
            )
            last_fit_pos = pos
            if prev_probs is None:
                prev_probs = current_params.initial_probs

        assert prev_probs is not None
        assert current_params is not None
        filtered = forward_filter_step(prev_probs, obs, current_params)
        prev_probs = filtered

        prob_map = {state: filtered[i] for i, state in enumerate(REGIME_STATES)}

        # Ghi nhận cặp (dự báo lọc tại t, nhãn quan sát nhân quả tại t) để hiệu chuẩn OOS
        vol_q75, range_q80, er_q60 = _window_thresholds(past_feats)
        actual_idx = _classify_point_against_thresholds(obs, vol_q75, range_q80, er_q60)
        oos_preds.append(prob_map)
        oos_actuals.append(REGIME_STATES[actual_idx])

        cal_slice_start = max(0, len(oos_preds) - cfg.calibration_window)
        calibration = compute_reliability_diagram(
            oos_preds[cal_slice_start:],
            oos_actuals[cal_slice_start:],
            num_bins=cfg.calibration_bins,
            min_samples=cfg.min_calibration_samples,
            max_ece=cfg.max_ece,
        )

        dominant_state = max(REGIME_STATES, key=lambda s: prob_map[s])
        dominant_label_vi = REGIME_LABELS_VI[dominant_state]
        tiers = {s: _tier_for_prob(prob_map[s]) for s in REGIME_STATES}

        if calibration.is_calibrated:
            rounded_probs = _round_percentages_to_100(prob_map)
            display_probs: dict[str, int] | None = rounded_probs
            display_summary_vi = " · ".join(
                f"{REGIME_LABELS_VI[s]} {rounded_probs[s]}%" for s in REGIME_STATES
            )
        else:
            display_probs = None
            display_summary_vi = "Chưa hiệu chuẩn — " + " · ".join(
                f"{REGIME_LABELS_VI[s]}: {tiers[s]}" for s in REGIME_STATES
            )

        history_points.append(
            HMMRegimePoint(
                index=bar_idx,
                filtered_probabilities=prob_map,
                dominant_state=dominant_state,
                dominant_label_vi=dominant_label_vi,
                tiers=tiers,
                calibration=calibration,
                display_probabilities=display_probs,
                display_summary_vi=display_summary_vi,
            )
        )

    if not history_points:
        return HMMRegimeAssessment(
            model_version=HMM_REGIME_MODEL_VERSION,
            display_title_vi=DISPLAY_TITLE_VI,
            status="INSUFFICIENT_DATA",
            reason_code="NO_VALID_REGIME_POINTS",
            bar_count=len(bars),
            latest=None,
            history=(),
        )

    return HMMRegimeAssessment(
        model_version=HMM_REGIME_MODEL_VERSION,
        display_title_vi=DISPLAY_TITLE_VI,
        status="OK",
        reason_code="HMM_FILTERED_OK",
        bar_count=len(bars),
        latest=history_points[-1],
        history=tuple(history_points),
    )
