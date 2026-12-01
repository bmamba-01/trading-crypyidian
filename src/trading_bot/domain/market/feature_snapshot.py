"""Hợp đồng thuần cho tính toán, chất lượng và replay của feature snapshot.

Module này không truy cập mạng, cơ sở dữ liệu hoặc đồng hồ hệ thống. Mọi mốc
thời gian, mã nguồn và ID dữ liệu được truyền vào để replay có thể tái lập.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import lru_cache
from types import MappingProxyType
from typing import Any
from uuid import UUID

from trading_bot.domain.market.anchored_vwap import (
    ANCHORED_VWAP_FORMULA_VERSION,
    anchored_vwap_from_swings,
    anchored_vwap_month_utc,
    anchored_vwap_week_utc,
)
from trading_bot.domain.market.features import (
    HURST_DFA_FORMULA_VERSION,
    adx_dmi,
    atr,
    bollinger_bands,
    efficiency_ratio,
    ema,
    hurst_dfa,
    macd,
    obv,
    realized_volatility,
    rsi,
    sma,
    true_range,
    vwap,
    zscore,
)
from trading_bot.domain.market.models import MarketSnapshot, OHLCVBar
from trading_bot.domain.market.sessions import (
    LIQUIDITY_FORMULA_VERSION,
    SESSION_STATS_FORMULA_VERSION,
    previous_week_high_low,
    session_range_percentiles,
    session_ranges,
)
from trading_bot.domain.market.structure import (
    ADAPTIVE_PIVOT_FORMULA_VERSION,
    adaptive_pivot_lookback,
)
from trading_bot.domain.market.validation import inspect_bar_series

FEATURE_SCHEMA_VERSION = "crypidian-feature-snapshot-v1"
DEFAULT_EMA_PERIODS = (20, 80, 200)
OBV_FORMULA_VERSION = "sig1-obv-v1"
MACD_FORMULA_VERSION = "sig1-macd-v1"


@dataclass(frozen=True, slots=True)
class ExtraFeatureSpec:
    """Đặc tả công thức và warm-up cho một feature mở rộng (opt-in) trong FeatureSnapshot."""

    name: str
    formula_version: str
    formula_spec: Mapping[str, object]
    description_vi: str


EXTRA_FEATURE_REGISTRY: Mapping[str, ExtraFeatureSpec] = MappingProxyType(
    {
        "obv": ExtraFeatureSpec(
            name="obv",
            formula_version=OBV_FORMULA_VERSION,
            formula_spec={
                "formula_version": OBV_FORMULA_VERSION,
                "seed": "zero_at_first_bar",
                "direction_source": "close_diff",
            },
            description_vi="On-Balance Volume tích lũy nhân quả trên chuỗi nến đóng.",
        ),
        "hurst_dfa_100": ExtraFeatureSpec(
            name="hurst_dfa_100",
            formula_version=HURST_DFA_FORMULA_VERSION,
            formula_spec={
                "formula_version": HURST_DFA_FORMULA_VERSION,
                "period": 100,
                "min_box": 4,
                "detrend_order": 1,
                "input": "log_returns",
            },
            description_vi=(
                "Chỉ số Hurst ước lượng bằng DFA bậc 1 trên 100 log-return "
                "(bổ sung bộ lọc ER40 của H06; H < 0.5: hồi quy, H > 0.5: xu hướng)."
            ),
        ),
        "macd_line": ExtraFeatureSpec(
            name="macd_line",
            formula_version=MACD_FORMULA_VERSION,
            formula_spec={
                "formula_version": MACD_FORMULA_VERSION,
                "fast": 12,
                "slow": 26,
                "signal": 9,
                "output": "line",
            },
            description_vi="Đường MACD = EMA(12) - EMA(26).",
        ),
        "macd_signal": ExtraFeatureSpec(
            name="macd_signal",
            formula_version=MACD_FORMULA_VERSION,
            formula_spec={
                "formula_version": MACD_FORMULA_VERSION,
                "fast": 12,
                "slow": 26,
                "signal": 9,
                "output": "signal",
            },
            description_vi="Đường tín hiệu EMA(9) của MACD.",
        ),
        "macd_histogram": ExtraFeatureSpec(
            name="macd_histogram",
            formula_version=MACD_FORMULA_VERSION,
            formula_spec={
                "formula_version": MACD_FORMULA_VERSION,
                "fast": 12,
                "slow": 26,
                "signal": 9,
                "output": "histogram",
            },
            description_vi="Histogram MACD = macd_line - macd_signal.",
        ),
        "anchored_vwap_week_utc": ExtraFeatureSpec(
            name="anchored_vwap_week_utc",
            formula_version=ANCHORED_VWAP_FORMULA_VERSION,
            formula_spec={
                "formula_version": ANCHORED_VWAP_FORMULA_VERSION,
                "anchor_rule": "week_start_utc",
                "price": "ohlc_typical_price",
                "precision": "decimal",
            },
            description_vi="Anchored VWAP reset vào đầu tuần UTC (thứ Hai 00:00 UTC).",
        ),
        "anchored_vwap_month_utc": ExtraFeatureSpec(
            name="anchored_vwap_month_utc",
            formula_version=ANCHORED_VWAP_FORMULA_VERSION,
            formula_spec={
                "formula_version": ANCHORED_VWAP_FORMULA_VERSION,
                "anchor_rule": "month_start_utc",
                "price": "ohlc_typical_price",
                "precision": "decimal",
            },
            description_vi="Anchored VWAP reset vào đầu tháng UTC (ngày 01, 00:00 UTC).",
        ),
        "anchored_vwap_confirmed_swing": ExtraFeatureSpec(
            name="anchored_vwap_confirmed_swing",
            formula_version=ANCHORED_VWAP_FORMULA_VERSION,
            formula_spec={
                "formula_version": ANCHORED_VWAP_FORMULA_VERSION,
                "anchor_rule": "confirmed_swing_pivot",
                "left_bars": 3,
                "right_bars": 3,
                "swing_kind": "all",
                "price": "ohlc_typical_price",
                "precision": "decimal",
            },
            description_vi="Anchored VWAP neo theo swing pivot đã xác nhận gần nhất.",
        ),
        "pwh": ExtraFeatureSpec(
            name="pwh",
            formula_version=LIQUIDITY_FORMULA_VERSION,
            formula_spec={
                "formula_version": LIQUIDITY_FORMULA_VERSION,
                "level": "previous_completed_utc_week_high",
            },
            description_vi="Đỉnh tuần UTC hoàn tất gần nhất (PWH).",
        ),
        "pwl": ExtraFeatureSpec(
            name="pwl",
            formula_version=LIQUIDITY_FORMULA_VERSION,
            formula_spec={
                "formula_version": LIQUIDITY_FORMULA_VERSION,
                "level": "previous_completed_utc_week_low",
            },
            description_vi="Đáy tuần UTC hoàn tất gần nhất (PWL).",
        ),
        "adaptive_pivot_lookback": ExtraFeatureSpec(
            name="adaptive_pivot_lookback",
            formula_version=ADAPTIVE_PIVOT_FORMULA_VERSION,
            formula_spec={
                "formula_version": ADAPTIVE_PIVOT_FORMULA_VERSION,
                "base_bars": 3,
                "min_bars": 2,
                "max_bars": 6,
                "baseline_window": 20,
                "min_atr_samples": 5,
            },
            description_vi="Cửa sổ lookback pivot thích ứng theo chế độ biến động ATR.",
        ),
        "asia_range_percentile": ExtraFeatureSpec(
            name="asia_range_percentile",
            formula_version=SESSION_STATS_FORMULA_VERSION,
            formula_spec={
                "formula_version": SESSION_STATS_FORMULA_VERSION,
                "session_key": "asia",
                "min_samples": 5,
                "method": "mid_rank_prior_completed_sessions",
            },
            description_vi="Phân vị độ rộng phiên Á hoàn tất gần nhất so với lịch sử trước đó.",
        ),
        "london_range_percentile": ExtraFeatureSpec(
            name="london_range_percentile",
            formula_version=SESSION_STATS_FORMULA_VERSION,
            formula_spec={
                "formula_version": SESSION_STATS_FORMULA_VERSION,
                "session_key": "london",
                "min_samples": 5,
                "method": "mid_rank_prior_completed_sessions",
            },
            description_vi=(
                "Phân vị độ rộng phiên London hoàn tất gần nhất so với lịch sử trước đó."
            ),
        ),
        "new_york_range_percentile": ExtraFeatureSpec(
            name="new_york_range_percentile",
            formula_version=SESSION_STATS_FORMULA_VERSION,
            formula_spec={
                "formula_version": SESSION_STATS_FORMULA_VERSION,
                "session_key": "new_york",
                "min_samples": 5,
                "method": "mid_rank_prior_completed_sessions",
            },
            description_vi=(
                "Phân vị độ rộng phiên New York hoàn tất gần nhất so với lịch sử trước đó."
            ),
        ),
    }
)


class MarketRegime(StrEnum):
    """Nhãn trạng thái thị trường; không biểu thị hướng mua/bán."""

    TREND = "TREND"
    RANGE = "RANGE"
    HIGH_VOLATILITY = "HIGH_VOLATILITY"
    UNKNOWN = "UNKNOWN"


class DataFreshness(StrEnum):
    """Trạng thái tuổi dữ liệu so với mốc tính snapshot."""

    FRESH = "FRESH"
    STALE = "STALE"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class FeatureSettings:
    """Tham số và version được ghim cho một lần tính feature."""

    code_hash: str
    schema_version: str = FEATURE_SCHEMA_VERSION
    formula_version: str = "crypidian-formulas-v1"
    expected_interval: timedelta = timedelta(hours=1)
    max_event_age: timedelta = timedelta(hours=2)
    regime_history: timedelta = timedelta(days=90)
    sma_period: int = 20
    ema_periods: tuple[int, ...] = DEFAULT_EMA_PERIODS
    atr_period: int = 14
    rsi_period: int = 14
    adx_period: int = 14
    bollinger_period: int = 20
    realized_volatility_period: int = 20
    efficiency_ratio_period: int = 40
    zscore_period: int = 20
    trend_adx_threshold: float = 20.0
    range_adx_max: float = 18.0
    range_efficiency_max: float = 0.25
    high_volatility_quantile: float = 0.90
    warmup_multiplier: int = 3
    warmup_rule: str = "3x_period"
    atr_seed_method: str = "wilder_first_period_sma"
    zscore_mode: str = "prior_samples_excluding_current"
    extra_features: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (
            not self.code_hash.strip()
            or not self.schema_version.strip()
            or not self.formula_version.strip()
        ):
            raise ValueError("Hash mã nguồn và version schema/công thức không được để trống.")
        if self.warmup_multiplier <= 0:
            raise ValueError("Hệ số warm-up phải lớn hơn 0.")
        if not self.warmup_rule.strip():
            raise ValueError("Quy tắc warm-up không được để trống.")
        if self.atr_seed_method != "wilder_first_period_sma":
            raise ValueError("Phương pháp seed ATR hiện tại chỉ hỗ trợ wilder_first_period_sma.")
        if self.zscore_mode not in ("prior_samples_excluding_current", "inclusive_current_sample"):
            raise ValueError(
                "zscore_mode phải là 'prior_samples_excluding_current' hoặc "
                "'inclusive_current_sample'."
            )
        if self.expected_interval <= timedelta(0):
            raise ValueError("Khoảng nến kỳ vọng phải lớn hơn 0.")
        if self.max_event_age < timedelta(0):
            raise ValueError("Tuổi dữ liệu tối đa không được âm.")
        if self.regime_history <= timedelta(0):
            raise ValueError("Khoảng lịch sử regime phải lớn hơn 0.")
        periods = (
            self.sma_period,
            *self.ema_periods,
            self.atr_period,
            self.rsi_period,
            self.adx_period,
            self.bollinger_period,
            self.realized_volatility_period,
            self.efficiency_ratio_period,
            self.zscore_period,
        )
        if not periods or any(isinstance(value, bool) or value <= 0 for value in periods):
            raise ValueError("Mọi chu kỳ feature phải là số nguyên dương.")
        if len(set(self.ema_periods)) != len(self.ema_periods):
            raise ValueError("Chu kỳ EMA không được trùng nhau.")
        numeric_settings = (
            self.trend_adx_threshold,
            self.range_adx_max,
            self.range_efficiency_max,
            self.high_volatility_quantile,
        )
        if not all(math.isfinite(value) for value in numeric_settings):
            raise ValueError("Ngưỡng regime phải là số hữu hạn.")
        if not 0.0 <= self.range_adx_max <= self.trend_adx_threshold <= 100.0:
            raise ValueError("Ngưỡng ADX range/trend phải nằm trong [0, 100] và không chồng lấn.")
        if not 0.0 <= self.range_efficiency_max <= 1.0:
            raise ValueError("Ngưỡng ER range phải nằm trong [0, 1].")
        if not 0.0 < self.high_volatility_quantile < 1.0:
            raise ValueError("Phân vị biến động cao phải nằm giữa 0 và 1.")
        if len(set(self.extra_features)) != len(self.extra_features):
            raise ValueError("Danh sách extra_features không được trùng tên.")
        unknown_extra = [name for name in self.extra_features if name not in EXTRA_FEATURE_REGISTRY]
        if unknown_extra:
            raise ValueError(
                f"extra_features chưa được đăng ký công thức: {', '.join(unknown_extra)}."
            )


@dataclass(frozen=True, slots=True)
class RegimeAssessment:
    """Kết quả phân loại regime có độ tin cậy, độ phủ và lý do."""

    label: MarketRegime
    confidence: float
    coverage: float
    reason_code: str
    reason_vi: str

    def __post_init__(self) -> None:
        if not math.isfinite(self.confidence) or not 0.0 <= self.confidence <= 1.0:
            raise ValueError("Độ tin cậy regime phải nằm trong [0, 1].")
        if not math.isfinite(self.coverage) or not 0.0 <= self.coverage <= 1.0:
            raise ValueError("Độ phủ regime phải nằm trong [0, 1].")
        if not self.reason_code.strip() or not self.reason_vi.strip():
            raise ValueError("Regime cần có mã lý do và giải thích tiếng Việt.")


@dataclass(frozen=True, slots=True)
class FeatureSnapshot:
    """Feature bất biến được gắn với đúng dữ liệu và version đã sinh ra nó."""

    snapshot_id: str
    content_hash: str
    workspace_id: UUID
    symbol: str
    timeframe: str
    as_of: datetime
    computed_at: datetime
    schema_hash: str
    formula_hash: str
    code_hash: str
    input_bar_ids: tuple[str, ...]
    input_event_ids: tuple[str, ...]
    features: Mapping[str, float | None]
    warmup: Mapping[str, bool]
    quality_flags: tuple[str, ...]
    data_freshness: DataFreshness
    data_coverage: float
    regime: RegimeAssessment
    is_usable: bool

    def __post_init__(self) -> None:
        _require_aware(self.as_of, "as_of")
        _require_aware(self.computed_at, "computed_at")
        if self.computed_at < self.as_of:
            raise ValueError("Thời điểm tính snapshot không được trước as_of.")
        if not self.symbol.strip() or not self.timeframe.strip():
            raise ValueError("Snapshot cần có symbol và timeframe.")
        if len(self.input_bar_ids) != len(self.input_event_ids):
            raise ValueError("Danh sách bar ID và event ID phải có cùng số lượng.")
        if not math.isfinite(self.data_coverage) or not 0.0 <= self.data_coverage <= 1.0:
            raise ValueError("Độ phủ dữ liệu phải nằm trong [0, 1].")
        if any(value is not None and not math.isfinite(value) for value in self.features.values()):
            raise ValueError("Feature snapshot không được chứa giá trị NaN hoặc vô hạn.")
        object.__setattr__(self, "features", MappingProxyType(dict(self.features)))
        object.__setattr__(self, "warmup", MappingProxyType(dict(self.warmup)))
        object.__setattr__(self, "quality_flags", tuple(sorted(set(self.quality_flags))))

    @property
    def warmup_complete(self) -> bool:
        """Cho biết mọi feature được yêu cầu đã vượt qua giai đoạn khởi tạo."""
        return bool(self.warmup) and all(self.warmup.values())

    def canonical_payload(self) -> dict[str, Any]:
        """Tạo payload canonical; loại computed_at để replay không phụ thuộc đồng hồ."""
        return {
            "as_of": _utc_iso(self.as_of),
            "code_hash": self.code_hash,
            "data_coverage": self.data_coverage,
            "data_freshness": self.data_freshness.value,
            "features": dict(self.features),
            "formula_hash": self.formula_hash,
            "input_bar_ids": list(self.input_bar_ids),
            "input_event_ids": list(self.input_event_ids),
            "is_usable": self.is_usable,
            "quality_flags": list(self.quality_flags),
            "regime": {
                "confidence": self.regime.confidence,
                "coverage": self.regime.coverage,
                "label": self.regime.label.value,
                "reason_code": self.regime.reason_code,
                "reason_vi": self.regime.reason_vi,
            },
            "schema_hash": self.schema_hash,
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "warmup": dict(self.warmup),
            "workspace_id": str(self.workspace_id),
        }

    def canonical_json(self) -> str:
        """Serialize nội dung theo khóa/thứ tự ổn định để hash và replay."""
        return _canonical_json(self.canonical_payload())


def _require_aware(value: datetime, name: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} phải có múi giờ.")


def _utc_iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _hash(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _bar_id(bar: OHLCVBar) -> str:
    return _cached_bar_id(bar.open_time, bar.symbol, bar.timeframe)


@lru_cache(maxsize=262_144)
def _cached_bar_id(open_time: datetime, symbol: str, timeframe: str) -> str:
    # Hàm thuần theo (open_time, symbol, timeframe); replay gọi lại cùng nến hàng nghìn lần.
    return _hash({"open_time": _utc_iso(open_time), "symbol": symbol, "timeframe": timeframe})


def _feature_names(settings: FeatureSettings) -> tuple[str, ...]:
    names = [f"sma_{settings.sma_period}"]
    names.extend(f"ema_{period}" for period in settings.ema_periods)
    names.extend(
        (
            "tr",
            f"atr_{settings.atr_period}",
            f"rsi_{settings.rsi_period}",
            f"plus_di_{settings.adx_period}",
            f"minus_di_{settings.adx_period}",
            f"dx_{settings.adx_period}",
            f"adx_{settings.adx_period}",
            f"bollinger_middle_{settings.bollinger_period}",
            f"bollinger_upper_{settings.bollinger_period}",
            f"bollinger_lower_{settings.bollinger_period}",
            f"realized_volatility_{settings.realized_volatility_period}",
            f"efficiency_ratio_{settings.efficiency_ratio_period}",
            f"zscore_{settings.zscore_period}",
            f"zscore_inclusive_{settings.zscore_period}",
            "session_vwap",
        )
    )
    if settings.extra_features:
        names.extend(settings.extra_features)
    return tuple(names)


def _extra_warmup_bars(name: str, settings: FeatureSettings) -> int:
    if name in ("obv", "anchored_vwap_week_utc", "anchored_vwap_month_utc"):
        return 1
    if name == "hurst_dfa_100":
        return 101
    if name == "macd_line":
        return settings.warmup_multiplier * 26
    if name in ("macd_signal", "macd_histogram"):
        return settings.warmup_multiplier * 26 + 9
    if name == "anchored_vwap_confirmed_swing":
        return 7
    if name in ("pwh", "pwl"):
        return max(1, math.ceil(timedelta(days=7) / settings.expected_interval))
    if name == "adaptive_pivot_lookback":
        return settings.atr_period + 4
    if name in (
        "asia_range_percentile",
        "london_range_percentile",
        "new_york_range_percentile",
    ):
        return max(1, math.ceil(timedelta(days=6) / settings.expected_interval))
    raise ValueError(f"extra_feature chưa hỗ trợ warm-up: {name}")


def _warmup_by_feature(settings: FeatureSettings, bar_count: int) -> dict[str, bool]:
    multiplier = settings.warmup_multiplier
    requirements = {
        f"sma_{settings.sma_period}": settings.sma_period,
        **{f"ema_{period}": multiplier * period for period in settings.ema_periods},
        "tr": 1,
        f"atr_{settings.atr_period}": multiplier * settings.atr_period,
        f"rsi_{settings.rsi_period}": multiplier * settings.rsi_period + 1,
        f"plus_di_{settings.adx_period}": multiplier * settings.adx_period + 1,
        f"minus_di_{settings.adx_period}": multiplier * settings.adx_period + 1,
        f"dx_{settings.adx_period}": multiplier * settings.adx_period + 1,
        f"adx_{settings.adx_period}": (multiplier + 1) * settings.adx_period,
        f"bollinger_middle_{settings.bollinger_period}": settings.bollinger_period,
        f"bollinger_upper_{settings.bollinger_period}": settings.bollinger_period,
        f"bollinger_lower_{settings.bollinger_period}": settings.bollinger_period,
        f"realized_volatility_{settings.realized_volatility_period}": (
            settings.realized_volatility_period + 1
        ),
        f"efficiency_ratio_{settings.efficiency_ratio_period}": (
            settings.efficiency_ratio_period + 1
        ),
        f"zscore_{settings.zscore_period}": (
            settings.zscore_period + 1
            if settings.zscore_mode == "prior_samples_excluding_current"
            else settings.zscore_period
        ),
        f"zscore_inclusive_{settings.zscore_period}": settings.zscore_period,
        "session_vwap": 1,
    }
    for extra_name in settings.extra_features:
        requirements[extra_name] = _extra_warmup_bars(extra_name, settings)
    return {name: bar_count >= count for name, count in requirements.items()}


def feature_schema_hash(
    feature_names: Sequence[str] | None = None,
    *,
    schema_version: str = FEATURE_SCHEMA_VERSION,
) -> str:
    """Tạo hash schema từ version và danh sách feature đã đăng ký."""
    names = (
        tuple(feature_names)
        if feature_names is not None
        else (
            "sma_20",
            "ema_20",
            "ema_80",
            "ema_200",
            "tr",
            "atr_14",
            "rsi_14",
            "plus_di_14",
            "minus_di_14",
            "dx_14",
            "adx_14",
            "bollinger_middle_20",
            "bollinger_upper_20",
            "bollinger_lower_20",
            "realized_volatility_20",
            "efficiency_ratio_40",
            "zscore_20",
            "zscore_inclusive_20",
            "session_vwap",
        )
    )
    if len(names) != len(set(names)) or any(not name.strip() for name in names):
        raise ValueError("Tên feature schema phải không rỗng và không trùng.")
    return _hash(
        {
            "fields": dict.fromkeys(sorted(names), "number|null"),
            "schema_version": schema_version,
        }
    )


def _formula_hash(settings: FeatureSettings) -> str:
    payload: dict[str, object] = {
        "atr_seed_method": settings.atr_seed_method,
        "bollinger_ddof": 0,
        "ema_seed": "first_sma",
        "ema_periods": list(settings.ema_periods),
        "efficiency_ratio_period": settings.efficiency_ratio_period,
        "formula_version": settings.formula_version,
        "expected_interval_microseconds": int(
            settings.expected_interval.total_seconds() * 1_000_000
        ),
        "max_event_age_microseconds": int(settings.max_event_age.total_seconds() * 1_000_000),
        "periods": {
            "adx": settings.adx_period,
            "atr": settings.atr_period,
            "bollinger": settings.bollinger_period,
            "realized_volatility": settings.realized_volatility_period,
            "rsi": settings.rsi_period,
            "sma": settings.sma_period,
            "zscore": settings.zscore_period,
        },
        "regime_thresholds": {
            "high_volatility_quantile": settings.high_volatility_quantile,
            "range_adx_max": settings.range_adx_max,
            "range_efficiency_max": settings.range_efficiency_max,
            "trend_adx_threshold": settings.trend_adx_threshold,
        },
        "rma_seed": "first_period_arithmetic_mean",
        "regime_history_microseconds": int(settings.regime_history.total_seconds() * 1_000_000),
        "vwap_price": "ohlc_typical_price",
        "vwap_reset": "utc_calendar_day",
        "warmup_multiplier": settings.warmup_multiplier,
        "warmup_rule": settings.warmup_rule,
        "zscore_mode": settings.zscore_mode,
        "zscore_window": settings.zscore_mode,
    }
    if settings.extra_features:
        # Chỉ thêm khóa extra_features khi chiến lược opt-in để giữ nguyên 100% hash cũ.
        payload["extra_features"] = {
            name: dict(EXTRA_FEATURE_REGISTRY[name].formula_spec)
            for name in sorted(settings.extra_features)
        }
    return _hash(payload)


def _compute_extra_features(
    bars: tuple[OHLCVBar, ...],
    highs: tuple[float, ...],
    lows: tuple[float, ...],
    closes: tuple[float, ...],
    atr_series: tuple[float | None, ...],
    settings: FeatureSettings,
) -> dict[str, float | None]:
    """Tính các feature mở rộng (opt-in) thuần nhân quả; chỉ chạy khi được yêu cầu."""
    requested = set(settings.extra_features)
    if not requested:
        return {}
    output: dict[str, float | None] = {}
    if "obv" in requested:
        volumes = tuple(float(bar.volume) for bar in bars)
        output["obv"] = obv(closes, volumes)[-1]
    if "hurst_dfa_100" in requested:
        output["hurst_dfa_100"] = hurst_dfa(closes, period=100)[-1]
    if requested & {"macd_line", "macd_signal", "macd_histogram"}:
        macd_line, macd_signal, macd_hist = macd(closes)
        if "macd_line" in requested:
            output["macd_line"] = macd_line[-1]
        if "macd_signal" in requested:
            output["macd_signal"] = macd_signal[-1]
        if "macd_histogram" in requested:
            output["macd_histogram"] = macd_hist[-1]
    if requested & {
        "anchored_vwap_week_utc",
        "anchored_vwap_month_utc",
        "anchored_vwap_confirmed_swing",
    }:
        open_times = tuple(bar.open_time for bar in bars)
        dec_highs = tuple(bar.high for bar in bars)
        dec_lows = tuple(bar.low for bar in bars)
        dec_closes = tuple(bar.close for bar in bars)
        dec_volumes = tuple(bar.volume for bar in bars)
        if "anchored_vwap_week_utc" in requested:
            val = anchored_vwap_week_utc(
                open_times, dec_highs, dec_lows, dec_closes, dec_volumes
            ).values[-1]
            output["anchored_vwap_week_utc"] = None if val is None else float(val)
        if "anchored_vwap_month_utc" in requested:
            val = anchored_vwap_month_utc(
                open_times, dec_highs, dec_lows, dec_closes, dec_volumes
            ).values[-1]
            output["anchored_vwap_month_utc"] = None if val is None else float(val)
        if "anchored_vwap_confirmed_swing" in requested:
            val = anchored_vwap_from_swings(
                open_times, dec_highs, dec_lows, dec_closes, dec_volumes
            ).values[-1]
            output["anchored_vwap_confirmed_swing"] = None if val is None else float(val)
    if requested & {"pwh", "pwl"}:
        open_times = tuple(bar.open_time for bar in bars)
        pwh_series, pwl_series = previous_week_high_low(
            open_times, highs, lows, settings.expected_interval
        )
        if "pwh" in requested:
            output["pwh"] = pwh_series[-1]
        if "pwl" in requested:
            output["pwl"] = pwl_series[-1]
    if "adaptive_pivot_lookback" in requested:
        lookback = adaptive_pivot_lookback(atr_series)[-1]
        output["adaptive_pivot_lookback"] = None if lookback is None else float(lookback)
    session_percentile_map = {
        "asia_range_percentile": "asia",
        "london_range_percentile": "london",
        "new_york_range_percentile": "new_york",
    }
    needed_sessions = requested & set(session_percentile_map)
    if needed_sessions:
        open_times = tuple(bar.open_time for bar in bars)
        ranges = session_ranges(open_times, highs, lows, settings.expected_interval)
        percentiles = session_range_percentiles(ranges)
        latest_by_key: dict[str, float | None] = {}
        for item in percentiles:
            latest_by_key[item.session_key] = item.percentile
        for feature_name in needed_sessions:
            output[feature_name] = latest_by_key.get(session_percentile_map[feature_name])
    return output


def _session_vwap(bars: tuple[OHLCVBar, ...]) -> tuple[float | None, ...]:
    output: list[float | None] = [None] * len(bars)
    start = 0
    while start < len(bars):
        session_day = bars[start].open_time.astimezone(UTC).date()
        end = start + 1
        while end < len(bars) and bars[end].open_time.astimezone(UTC).date() == session_day:
            end += 1
        prices = tuple(
            (float(bar.high) + float(bar.low) + float(bar.close)) / 3.0 for bar in bars[start:end]
        )
        volumes = tuple(float(bar.volume) for bar in bars[start:end])
        output[start:end] = vwap(prices, volumes)
        start = end
    return tuple(output)


def _quantile(values: Sequence[float], quantile: float) -> float:
    ordered = sorted(values)
    position = (len(ordered) - 1) * quantile
    lower_index = math.floor(position)
    upper_index = math.ceil(position)
    if lower_index == upper_index:
        return ordered[lower_index]
    weight = position - lower_index
    return ordered[lower_index] * (1.0 - weight) + ordered[upper_index] * weight


def _regime_assessment(
    features: Mapping[str, float | None],
    rv_history: Sequence[float | None],
    settings: FeatureSettings,
    *,
    data_usable: bool,
) -> RegimeAssessment:
    required = (
        features.get(f"adx_{settings.adx_period}"),
        features.get(f"efficiency_ratio_{settings.efficiency_ratio_period}"),
        features.get(f"realized_volatility_{settings.realized_volatility_period}"),
    )
    available = sum(value is not None for value in required)
    history_count = math.ceil(settings.regime_history / settings.expected_interval)
    past_values = [value for value in rv_history[-history_count - 1 : -1] if value is not None]
    coverage = min(1.0, available / len(required))
    if not data_usable:
        return RegimeAssessment(
            MarketRegime.UNKNOWN,
            0.0,
            coverage,
            "DATA_QUALITY_BLOCKED",
            "Chất lượng dữ liệu chưa đạt.",
        )
    if available != len(required) or len(past_values) < history_count:
        history_coverage = min(1.0, len(past_values) / history_count)
        return RegimeAssessment(
            MarketRegime.UNKNOWN,
            0.0,
            min(coverage, history_coverage),
            "REGIME_WARMUP_INCOMPLETE",
            "Chưa đủ feature hoặc lịch sử để phân loại trạng thái thị trường.",
        )

    adx_value, er_value, current_rv = required
    assert adx_value is not None
    assert er_value is not None
    assert current_rv is not None
    threshold = _quantile(past_values, settings.high_volatility_quantile)
    if current_rv > threshold:
        confidence = (
            1.0 if threshold == 0.0 else min(1.0, 0.5 + 0.5 * (current_rv - threshold) / current_rv)
        )
        return RegimeAssessment(
            MarketRegime.HIGH_VOLATILITY,
            confidence,
            1.0,
            "RV_ABOVE_PRIOR_QUANTILE",
            "Biến động hiện tại vượt phân vị lịch sử; không xác định hướng giao dịch.",
        )
    if adx_value >= settings.trend_adx_threshold:
        confidence = min(
            1.0,
            (adx_value - settings.trend_adx_threshold) / (100.0 - settings.trend_adx_threshold),
        )
        return RegimeAssessment(
            MarketRegime.TREND,
            confidence,
            1.0,
            "ADX_TREND_THRESHOLD",
            "ADX vượt ngưỡng xu hướng; nhãn này không cho biết hướng mua/bán.",
        )
    if adx_value < settings.range_adx_max and er_value < settings.range_efficiency_max:
        confidence = min(
            (settings.range_adx_max - adx_value) / settings.range_adx_max,
            (settings.range_efficiency_max - er_value) / settings.range_efficiency_max,
        )
        return RegimeAssessment(
            MarketRegime.RANGE,
            max(0.0, confidence),
            1.0,
            "ADX_ER_RANGE_THRESHOLDS",
            "ADX và ER thấp theo ngưỡng range; đây không phải tín hiệu đảo chiều.",
        )
    return RegimeAssessment(
        MarketRegime.UNKNOWN,
        0.0,
        1.0,
        "NO_REGIME_RULE_MATCHED",
        "Các feature hiện tại không thỏa quy tắc phân loại regime đã ghim.",
    )


class FeatureCalculator:
    """Tính feature snapshot từ đúng một chuỗi symbol/timeframe."""

    def __init__(self, settings: FeatureSettings) -> None:
        self.settings = settings

    def calculate(
        self,
        snapshot: MarketSnapshot,
        *,
        workspace_id: UUID,
        input_event_ids: Sequence[str],
        symbol: str | None = None,
        timeframe: str | None = None,
        computed_at: datetime | None = None,
    ) -> FeatureSnapshot:
        """Tạo snapshot bất biến; mọi ID/version và đồng hồ đều do caller cấp."""
        calculation_time = computed_at or snapshot.as_of
        _require_aware(calculation_time, "computed_at")
        if calculation_time < snapshot.as_of:
            raise ValueError("Thời điểm tính snapshot không được trước as_of.")
        if len(input_event_ids) != len(snapshot.bars):
            raise ValueError("Số lượng event ID phải khớp chính xác với số lượng nến.")
        if any(not value.strip() for value in input_event_ids):
            raise ValueError("Event ID không được để trống.")
        if len(set(input_event_ids)) != len(input_event_ids):
            raise ValueError("Mỗi event ID đầu vào phải là duy nhất.")
        paired_bars = sorted(
            zip(snapshot.bars, input_event_ids, strict=True),
            key=lambda pair: (pair[0].open_time, pair[0].event_at, pair[1]),
        )
        bars = tuple(pair[0] for pair in paired_bars)
        event_ids = tuple(pair[1] for pair in paired_bars)
        identities = {(bar.symbol, bar.timeframe) for bar in bars}
        if len(identities) > 1:
            raise ValueError("Một feature snapshot chỉ được chứa một symbol và timeframe.")
        if bars:
            bar_symbol, bar_timeframe = next(iter(identities))
            if symbol is not None and symbol != bar_symbol:
                raise ValueError("Symbol truyền vào không khớp dữ liệu nến.")
            if timeframe is not None and timeframe != bar_timeframe:
                raise ValueError("Timeframe truyền vào không khớp dữ liệu nến.")
            symbol, timeframe = bar_symbol, bar_timeframe
            quality = inspect_bar_series(
                bars,
                as_of=snapshot.as_of,
                expected_interval=self.settings.expected_interval,
                max_event_age=self.settings.max_event_age,
                expected_range_start=bars[0].open_time,
                expected_range_end=bars[-1].open_time + self.settings.expected_interval,
                backfill_complete=True,
            )
        else:
            if not symbol or not timeframe:
                raise ValueError("Snapshot rỗng cần có symbol và timeframe tường minh.")
            quality = inspect_bar_series(
                (),
                as_of=snapshot.as_of,
                expected_interval=self.settings.expected_interval,
                max_event_age=self.settings.max_event_age,
            )

        closes = tuple(float(bar.close) for bar in bars)
        highs = tuple(float(bar.high) for bar in bars)
        lows = tuple(float(bar.low) for bar in bars)
        feature_names = _feature_names(self.settings)
        feature_values: dict[str, float | None] = {}
        if bars:
            feature_values[f"sma_{self.settings.sma_period}"] = sma(
                closes, self.settings.sma_period
            )[-1]
            for period in self.settings.ema_periods:
                feature_values[f"ema_{period}"] = ema(closes, period)[-1]
            ranges = true_range(highs, lows, closes)
            feature_values["tr"] = ranges[-1]
            atr_series = atr(highs, lows, closes, self.settings.atr_period)
            feature_values[f"atr_{self.settings.atr_period}"] = atr_series[-1]
            feature_values[f"rsi_{self.settings.rsi_period}"] = rsi(
                closes, self.settings.rsi_period
            )[-1]
            positive_di, negative_di, dx_values, adx_values = adx_dmi(
                highs, lows, closes, self.settings.adx_period
            )
            feature_values[f"plus_di_{self.settings.adx_period}"] = positive_di[-1]
            feature_values[f"minus_di_{self.settings.adx_period}"] = negative_di[-1]
            feature_values[f"dx_{self.settings.adx_period}"] = dx_values[-1]
            feature_values[f"adx_{self.settings.adx_period}"] = adx_values[-1]
            bb_mid, bb_upper, bb_lower = bollinger_bands(closes, self.settings.bollinger_period)
            feature_values[f"bollinger_middle_{self.settings.bollinger_period}"] = bb_mid[-1]
            feature_values[f"bollinger_upper_{self.settings.bollinger_period}"] = bb_upper[-1]
            feature_values[f"bollinger_lower_{self.settings.bollinger_period}"] = bb_lower[-1]
            feature_values[f"realized_volatility_{self.settings.realized_volatility_period}"] = (
                realized_volatility(closes, self.settings.realized_volatility_period)[-1]
            )
            feature_values[f"efficiency_ratio_{self.settings.efficiency_ratio_period}"] = (
                efficiency_ratio(closes, self.settings.efficiency_ratio_period)[-1]
            )
            feature_values[f"zscore_{self.settings.zscore_period}"] = zscore(
                closes,
                self.settings.zscore_period,
                inclusive=(self.settings.zscore_mode == "inclusive_current_sample"),
            )[-1]
            feature_values[f"zscore_inclusive_{self.settings.zscore_period}"] = zscore(
                closes, self.settings.zscore_period, inclusive=True
            )[-1]
            feature_values["session_vwap"] = _session_vwap(bars)[-1]
            if self.settings.extra_features:
                feature_values.update(
                    _compute_extra_features(bars, highs, lows, closes, atr_series, self.settings)
                )
        else:
            feature_values = dict.fromkeys(feature_names)

        # Giữ schema ổn định, kể cả khi một chuỗi còn đang ở warm-up.
        feature_values = {name: feature_values.get(name) for name in feature_names}
        warmup = _warmup_by_feature(self.settings, len(bars))
        quality_flags: list[str] = []
        if not bars:
            quality_flags.append("EMPTY_INPUT")
        if quality.duplicate_keys:
            quality_flags.append("DUPLICATE_BARS")
        if quality.gap_after:
            quality_flags.append("BAR_GAP")
        if quality.future_available_count:
            quality_flags.append("FUTURE_INPUT")
        if quality.unclosed_count:
            quality_flags.append("UNCLOSED_BAR")
        if quality.missing_expected_open_times:
            quality_flags.append("MISSING_BARS")
        if quality.backfill_complete is False:
            quality_flags.append("BACKFILL_INCOMPLETE")
        if quality.stale:
            quality_flags.append("STALE_DATA")
        if not all(warmup.values()):
            quality_flags.append("WARMUP_INCOMPLETE")
        if any(warmup[name] and value is None for name, value in feature_values.items()):
            quality_flags.append("FEATURE_UNDEFINED")
        data_usable = quality.is_usable and all(warmup.values())
        freshness = (
            DataFreshness.UNKNOWN
            if not bars
            else DataFreshness.STALE
            if quality.stale
            else DataFreshness.FRESH
        )
        unique_bar_count = len({_bar_id(bar) for bar in bars})
        expected_count = unique_bar_count + len(quality.missing_expected_open_times) if bars else 0
        data_coverage = unique_bar_count / expected_count if expected_count else 0.0
        rv_values = (
            realized_volatility(closes, self.settings.realized_volatility_period) if bars else ()
        )
        regime = _regime_assessment(
            feature_values,
            rv_values,
            self.settings,
            data_usable=data_usable,
        )
        schema_hash = feature_schema_hash(
            feature_names, schema_version=self.settings.schema_version
        )
        formula_hash = _formula_hash(self.settings)
        input_bar_ids = tuple(_bar_id(bar) for bar in bars)
        snapshot_seed = {
            "as_of": _utc_iso(snapshot.as_of),
            "code_hash": self.settings.code_hash,
            "data_coverage": data_coverage,
            "data_freshness": freshness.value,
            "features": feature_values,
            "formula_hash": formula_hash,
            "input_bar_ids": list(input_bar_ids),
            "input_event_ids": list(event_ids),
            "is_usable": data_usable,
            "quality_flags": sorted(set(quality_flags)),
            "regime": {
                "confidence": regime.confidence,
                "coverage": regime.coverage,
                "label": regime.label.value,
                "reason_code": regime.reason_code,
                "reason_vi": regime.reason_vi,
            },
            "schema_hash": schema_hash,
            "symbol": symbol,
            "timeframe": timeframe,
            "warmup": warmup,
            "workspace_id": str(workspace_id),
        }
        content_hash = _hash(snapshot_seed)
        return FeatureSnapshot(
            snapshot_id=content_hash,
            content_hash=content_hash,
            workspace_id=workspace_id,
            symbol=symbol,
            timeframe=timeframe,
            as_of=snapshot.as_of,
            computed_at=calculation_time,
            schema_hash=schema_hash,
            formula_hash=formula_hash,
            code_hash=self.settings.code_hash,
            input_bar_ids=input_bar_ids,
            input_event_ids=event_ids,
            features=feature_values,
            warmup=warmup,
            quality_flags=tuple(quality_flags),
            data_freshness=freshness,
            data_coverage=data_coverage,
            regime=regime,
            is_usable=data_usable,
        )
