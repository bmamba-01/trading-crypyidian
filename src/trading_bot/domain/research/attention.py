"""Tính điểm chú ý tương đối từ snapshot do caller đã lọc quyền sử dụng."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from enum import StrEnum

FORMULA_VERSION = "attention-v1"
_METRIC_COUNT = 3
_MINIMUM_BASELINE_SAMPLES = 20
_MINIMUM_COMPONENTS = 2
_DECIMAL_PRECISION = 28


class AttentionMetric(StrEnum):
    """Metric mô tả hoạt động thị trường, không biểu thị hướng giá."""

    QUOTE_VOLUME = "quote_volume"
    OPEN_INTEREST_CHANGE_24H = "open_interest_change_24h"
    FUNDING_RATE = "funding_rate"


class AttentionStatus(StrEnum):
    """Mức đầy đủ của kết quả attention."""

    AVAILABLE = "available"
    DEGRADED = "degraded"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class AttentionObservation:
    """Một giá trị metric có scope và thời điểm nguồn/hệ thống biết."""

    metric: AttentionMetric
    symbol: str
    source_id: str
    window_seconds: int
    seasonality_bucket: str
    value: Decimal | int | float | None
    observed_at: datetime
    available_at: datetime


@dataclass(frozen=True, slots=True)
class AttentionComponent:
    """Phân vị của một metric cùng lượng mẫu và độ cũ của snapshot."""

    metric: AttentionMetric
    percentile: Decimal
    baseline_count: int
    freshness_seconds: int


@dataclass(frozen=True, slots=True)
class AttentionScore:
    """Kết quả có thể replay, gồm coverage và nguyên nhân dữ liệu thiếu."""

    symbol: str
    source_id: str
    window_seconds: int
    seasonality_bucket: str
    as_of: datetime
    formula_version: str
    score: Decimal | None
    coverage: Decimal
    status: AttentionStatus
    components: tuple[AttentionComponent, ...]
    missingness: tuple[tuple[str, str], ...]
    minimum_baseline_samples: int
    minimum_components: int
    freshness_limits_seconds: tuple[tuple[str, int], ...]


def _as_utc(value: datetime) -> datetime | None:
    if value.tzinfo is None or value.utcoffset() is None:
        return None
    return value.astimezone(UTC)


def _numeric_value(value: Decimal | int | float | None) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except ValueError, TypeError, ArithmeticError:
        return None
    if not result.is_finite():
        return None
    return result


def _scope_matches(
    observation: AttentionObservation,
    *,
    symbol: str,
    source_id: str,
    window_seconds: int,
    seasonality_bucket: str,
) -> bool:
    return (
        observation.symbol == symbol
        and observation.source_id == source_id
        and observation.window_seconds == window_seconds
        and observation.seasonality_bucket == seasonality_bucket
    )


def _rank(value: Decimal, baseline: Sequence[Decimal]) -> Decimal:
    less = sum(sample < value for sample in baseline)
    equal = sum(sample == value for sample in baseline)
    with localcontext() as context:
        context.prec = _DECIMAL_PRECISION
        context.rounding = ROUND_HALF_EVEN
        return (
            Decimal(100)
            * (Decimal(less) + Decimal("0.5") * Decimal(equal))
            / Decimal(len(baseline))
        )


def calculate_attention_score(
    *,
    symbol: str,
    source_id: str,
    window_seconds: int,
    seasonality_bucket: str,
    as_of: datetime,
    current_observations: Sequence[AttentionObservation],
    baseline_observations: Sequence[AttentionObservation],
    max_age_by_metric: Mapping[AttentionMetric, timedelta],
) -> AttentionScore:
    """Tính điểm hoạt động tương đối mà không suy ra hướng hoặc phát lệnh.

    Caller chịu trách nhiệm chỉ truyền snapshot đã qua cổng quyền sử dụng dữ
    liệu. Hàm này không truy cập DB, mạng, collector, DecisionSnapshot hay bot.
    """

    as_of_utc = _as_utc(as_of)
    if as_of_utc is None:
        raise ValueError("as_of phải có timezone")
    if not symbol.strip() or not source_id.strip() or not seasonality_bucket.strip():
        raise ValueError("symbol, source_id và seasonality_bucket không được rỗng")
    if window_seconds <= 0:
        raise ValueError("window_seconds phải lớn hơn 0")
    freshness_limits: dict[AttentionMetric, timedelta] = {}
    for metric, max_age in max_age_by_metric.items():
        if not isinstance(metric, AttentionMetric):
            raise ValueError("khóa freshness phải là AttentionMetric")
        if (
            not isinstance(max_age, timedelta)
            or max_age <= timedelta(0)
            or max_age.microseconds != 0
        ):
            raise ValueError("mọi giới hạn freshness phải là timedelta dương")
        freshness_limits[metric] = max_age

    limits_seconds = tuple(
        (metric.value, int(freshness_limits[metric].total_seconds()))
        for metric in AttentionMetric
        if metric in freshness_limits
    )

    components: list[AttentionComponent] = []
    missingness: list[tuple[str, str]] = []

    for metric in AttentionMetric:
        candidates = [item for item in current_observations if item.metric is metric]
        if len(candidates) > 1:
            missingness.append((metric.value, "duplicate_current"))
            continue
        if not candidates:
            missingness.append((metric.value, "missing_current"))
            continue
        current = candidates[0]
        if not _scope_matches(
            current,
            symbol=symbol,
            source_id=source_id,
            window_seconds=window_seconds,
            seasonality_bucket=seasonality_bucket,
        ):
            missingness.append((metric.value, "scope_mismatch"))
            continue
        observed_at = _as_utc(current.observed_at)
        available_at = _as_utc(current.available_at)
        if observed_at is None or available_at is None or available_at < observed_at:
            missingness.append((metric.value, "invalid_current"))
            continue
        if observed_at > as_of_utc or available_at > as_of_utc:
            missingness.append((metric.value, "future_current"))
            continue
        value = _numeric_value(current.value)
        if value is None or (metric is AttentionMetric.QUOTE_VOLUME and value < 0):
            missingness.append((metric.value, "invalid_current"))
            continue
        metric_max_age = freshness_limits.get(metric)
        if metric_max_age is None:
            missingness.append((metric.value, "missing_freshness_policy"))
            continue
        age = as_of_utc - observed_at
        if age > metric_max_age:
            missingness.append((metric.value, "stale_current"))
            continue

        normalized_current = value if metric is AttentionMetric.QUOTE_VOLUME else abs(value)
        history: list[Decimal] = []
        for sample in baseline_observations:
            if sample.metric is not metric or not _scope_matches(
                sample,
                symbol=symbol,
                source_id=source_id,
                window_seconds=window_seconds,
                seasonality_bucket=seasonality_bucket,
            ):
                continue
            sample_observed_at = _as_utc(sample.observed_at)
            sample_available_at = _as_utc(sample.available_at)
            if (
                sample_observed_at is None
                or sample_available_at is None
                or sample_available_at < sample_observed_at
                or sample_observed_at >= observed_at
                or sample_observed_at > as_of_utc
                or sample_available_at > as_of_utc
            ):
                continue
            sample_value = _numeric_value(sample.value)
            if sample_value is None or (
                metric is AttentionMetric.QUOTE_VOLUME and sample_value < 0
            ):
                continue
            history.append(
                sample_value if metric is AttentionMetric.QUOTE_VOLUME else abs(sample_value)
            )

        if len(history) < _MINIMUM_BASELINE_SAMPLES:
            missingness.append((metric.value, "insufficient_baseline"))
            continue
        components.append(
            AttentionComponent(
                metric=metric,
                percentile=_rank(normalized_current, history),
                baseline_count=len(history),
                freshness_seconds=max(0, int(age.total_seconds())),
            )
        )

    with localcontext() as context:
        context.prec = _DECIMAL_PRECISION
        context.rounding = ROUND_HALF_EVEN
        coverage = Decimal(len(components)) / Decimal(_METRIC_COUNT)
    if len(components) == _METRIC_COUNT:
        status = AttentionStatus.AVAILABLE
    elif len(components) >= _MINIMUM_COMPONENTS:
        status = AttentionStatus.DEGRADED
    else:
        status = AttentionStatus.UNKNOWN
    if len(components) >= _MINIMUM_COMPONENTS:
        with localcontext() as context:
            context.prec = _DECIMAL_PRECISION
            context.rounding = ROUND_HALF_EVEN
            score = sum((component.percentile for component in components), Decimal(0)) / Decimal(
                len(components)
            )
    else:
        score = None

    return AttentionScore(
        symbol=symbol,
        source_id=source_id,
        window_seconds=window_seconds,
        seasonality_bucket=seasonality_bucket,
        as_of=as_of_utc,
        formula_version=FORMULA_VERSION,
        score=score,
        coverage=coverage,
        status=status,
        components=tuple(components),
        missingness=tuple(missingness),
        minimum_baseline_samples=_MINIMUM_BASELINE_SAMPLES,
        minimum_components=_MINIMUM_COMPONENTS,
        freshness_limits_seconds=limits_seconds,
    )
