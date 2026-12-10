from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext

import pytest

from trading_bot.domain.research.attention import (
    AttentionMetric,
    AttentionObservation,
    AttentionStatus,
    calculate_attention_score,
)

AS_OF = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
SCOPE = {
    "symbol": "BTCUSDT",
    "source_id": "binance-usdm-market",
    "window_seconds": 86_400,
    "seasonality_bucket": "utc-weekday-3-hour-12",
}
MAX_AGE = timedelta(hours=2)
MAX_AGE_BY_METRIC = dict.fromkeys(AttentionMetric, MAX_AGE)


def _observation(
    metric: AttentionMetric,
    value: Decimal | int | float | None,
    *,
    observed_at: datetime = AS_OF - timedelta(minutes=5),
    available_at: datetime = AS_OF - timedelta(minutes=4),
    **scope: object,
) -> AttentionObservation:
    return AttentionObservation(
        metric=metric,
        value=value,
        observed_at=observed_at,
        available_at=available_at,
        **(SCOPE | scope),
    )


def _baseline(metric: AttentionMetric, values: list[int]) -> list[AttentionObservation]:
    return [
        _observation(
            metric,
            value,
            observed_at=AS_OF - timedelta(days=index + 1),
            available_at=AS_OF - timedelta(days=index + 1) + timedelta(minutes=1),
        )
        for index, value in enumerate(values)
    ]


def _calculate(
    current: list[AttentionObservation],
    baseline: list[AttentionObservation],
    **kwargs: object,
):
    scope = SCOPE.copy()
    for key in tuple(kwargs):
        if key in scope:
            scope[key] = kwargs.pop(key)
    return calculate_attention_score(
        symbol=str(scope["symbol"]),
        source_id=str(scope["source_id"]),
        window_seconds=int(scope["window_seconds"]),
        seasonality_bucket=str(scope["seasonality_bucket"]),
        as_of=AS_OF,
        current_observations=current,
        baseline_observations=baseline,
        max_age_by_metric=MAX_AGE_BY_METRIC,
        **kwargs,
    )


def _complete_data() -> tuple[list[AttentionObservation], list[AttentionObservation]]:
    current = [
        _observation(AttentionMetric.QUOTE_VOLUME, 25),
        _observation(AttentionMetric.OPEN_INTEREST_CHANGE_24H, -25),
        _observation(AttentionMetric.FUNDING_RATE, -25),
    ]
    baseline = []
    baseline.extend(_baseline(AttentionMetric.QUOTE_VOLUME, list(range(20))))
    baseline.extend(_baseline(AttentionMetric.OPEN_INTEREST_CHANGE_24H, list(range(-10, 10))))
    baseline.extend(_baseline(AttentionMetric.FUNDING_RATE, list(range(-10, 10))))
    return current, baseline


def test_attention_score_is_deterministic_versioned_and_scoped() -> None:
    current, baseline = _complete_data()

    result = _calculate(current, baseline)

    assert result.formula_version == "attention-v1"
    assert result.status is AttentionStatus.AVAILABLE
    assert result.coverage == Decimal("1")
    assert result.score is not None
    assert result.score == Decimal("100")
    assert result.score == _calculate(list(reversed(current)), list(reversed(baseline))).score
    assert len(result.components) == 3


def test_decimal_context_of_caller_does_not_change_attention_result() -> None:
    current, baseline = _complete_data()
    current[0] = _observation(AttentionMetric.QUOTE_VOLUME, Decimal("2.5"))
    current[2] = _observation(
        AttentionMetric.FUNDING_RATE,
        -25,
        observed_at=AS_OF - timedelta(hours=3),
        available_at=AS_OF - timedelta(hours=3),
    )
    baseline = [
        sample for sample in baseline if sample.metric is not AttentionMetric.QUOTE_VOLUME
    ] + _baseline(AttentionMetric.QUOTE_VOLUME, list(range(21)))
    expected = _calculate(current, baseline)

    with localcontext() as context:
        context.prec = 4
        context.rounding = ROUND_HALF_UP
        actual = _calculate(current, baseline)

    assert actual.score == expected.score
    assert actual.coverage == expected.coverage
    assert actual.components == expected.components


def test_open_interest_and_funding_sign_do_not_add_direction() -> None:
    current, baseline = _complete_data()
    first = _calculate(current, baseline)
    flipped = [
        _observation(
            item.metric,
            -item.value if item.metric is not AttentionMetric.QUOTE_VOLUME else item.value,
        )
        for item in current
    ]

    assert first.score == _calculate(flipped, baseline).score


def test_empirical_midrank_handles_ties_and_zero_as_a_valid_value() -> None:
    current, baseline = _complete_data()
    current = [_observation(AttentionMetric.QUOTE_VOLUME, 0)]
    baseline = [
        sample for sample in baseline if sample.metric is not AttentionMetric.QUOTE_VOLUME
    ] + _baseline(AttentionMetric.QUOTE_VOLUME, [0] * 20)
    current.extend(
        sample
        for sample in _complete_data()[0]
        if sample.metric is not AttentionMetric.QUOTE_VOLUME
    )

    result = _calculate(current, baseline)

    assert result.status is AttentionStatus.AVAILABLE
    assert next(
        component
        for component in result.components
        if component.metric is AttentionMetric.QUOTE_VOLUME
    ).percentile == Decimal("50")
    assert all(reason[0] != AttentionMetric.QUOTE_VOLUME.value for reason in result.missingness)


def test_two_components_are_degraded_and_missing_metric_is_not_zero() -> None:
    current, baseline = _complete_data()
    stale_volume = _observation(
        AttentionMetric.QUOTE_VOLUME,
        100,
        observed_at=AS_OF - timedelta(hours=3),
        available_at=AS_OF - timedelta(hours=3),
    )
    current[0] = stale_volume

    result = _calculate(current, baseline)

    assert result.status is AttentionStatus.DEGRADED
    assert result.coverage == Decimal(2) / Decimal(3)
    assert result.score is not None
    assert (AttentionMetric.QUOTE_VOLUME.value, "stale_current") in result.missingness
    assert all(
        component.metric is not AttentionMetric.QUOTE_VOLUME for component in result.components
    )


def test_insufficient_coverage_returns_unknown_and_no_score() -> None:
    current, baseline = _complete_data()
    current = current[:1]
    baseline = [sample for sample in baseline if sample.metric is AttentionMetric.QUOTE_VOLUME]

    result = _calculate(current, baseline)

    assert result.status is AttentionStatus.UNKNOWN
    assert result.score is None
    assert result.coverage == Decimal(1) / Decimal(3)


def test_future_or_wrong_scope_baseline_cannot_enter_as_of_rank() -> None:
    current, baseline = _complete_data()
    baseline.append(
        _observation(
            AttentionMetric.QUOTE_VOLUME,
            10_000,
            observed_at=AS_OF + timedelta(seconds=1),
            available_at=AS_OF + timedelta(minutes=1),
        )
    )
    baseline.append(
        _observation(
            AttentionMetric.QUOTE_VOLUME,
            10_000,
            observed_at=AS_OF - timedelta(days=1),
            available_at=AS_OF - timedelta(hours=1),
            source_id="unapproved-source",
        )
    )
    expected = _calculate(current, baseline[:-2]).score

    assert _calculate(current, baseline).score == expected


def test_invalid_baseline_sample_is_excluded_from_minimum_count() -> None:
    current = [_observation(AttentionMetric.QUOTE_VOLUME, 25)]
    baseline = _baseline(AttentionMetric.QUOTE_VOLUME, list(range(19)))
    baseline.append(
        _observation(
            AttentionMetric.QUOTE_VOLUME,
            float("inf"),
            observed_at=AS_OF - timedelta(days=21),
            available_at=AS_OF - timedelta(days=21) + timedelta(minutes=1),
        )
    )

    result = _calculate(current, baseline)

    assert result.status is AttentionStatus.UNKNOWN
    assert (AttentionMetric.QUOTE_VOLUME.value, "insufficient_baseline") in result.missingness


def test_negative_quote_volume_is_reported_as_invalid_current() -> None:
    current = [_observation(AttentionMetric.QUOTE_VOLUME, -1)]
    baseline = _baseline(AttentionMetric.QUOTE_VOLUME, list(range(20)))

    result = _calculate(current, baseline)

    assert result.status is AttentionStatus.UNKNOWN
    assert (AttentionMetric.QUOTE_VOLUME.value, "invalid_current") in result.missingness


def test_wrong_scope_current_and_future_current_are_not_scored() -> None:
    current, baseline = _complete_data()
    current[0] = _observation(
        AttentionMetric.QUOTE_VOLUME,
        25,
        source_id="unapproved-source",
    )
    current[2] = _observation(
        AttentionMetric.FUNDING_RATE,
        25,
        observed_at=AS_OF + timedelta(seconds=1),
        available_at=AS_OF + timedelta(seconds=2),
    )

    result = _calculate(current, baseline)

    assert result.status is AttentionStatus.UNKNOWN
    assert (AttentionMetric.QUOTE_VOLUME.value, "scope_mismatch") in result.missingness
    assert (AttentionMetric.FUNDING_RATE.value, "future_current") in result.missingness


def test_missing_baseline_and_invalid_values_are_reported() -> None:
    current = [_observation(AttentionMetric.QUOTE_VOLUME, float("nan"))]
    baseline = _baseline(AttentionMetric.QUOTE_VOLUME, list(range(10)))

    result = _calculate(current, baseline)

    assert result.status is AttentionStatus.UNKNOWN
    assert result.score is None
    assert (AttentionMetric.QUOTE_VOLUME.value, "invalid_current") in result.missingness


@pytest.mark.parametrize(
    "kwargs",
    [
        {"window_seconds": 0},
    ],
)
def test_invalid_scoring_policy_is_rejected(kwargs: dict[str, int]) -> None:
    current, baseline = _complete_data()
    with pytest.raises(ValueError, match="window_seconds"):
        _calculate(current, baseline, **kwargs)


def test_missing_freshness_policy_and_duplicate_current_fail_closed() -> None:
    current, baseline = _complete_data()
    current.append(current[0])
    result = calculate_attention_score(
        symbol=str(SCOPE["symbol"]),
        source_id=str(SCOPE["source_id"]),
        window_seconds=int(SCOPE["window_seconds"]),
        seasonality_bucket=str(SCOPE["seasonality_bucket"]),
        as_of=AS_OF,
        current_observations=current,
        baseline_observations=baseline,
        max_age_by_metric=dict.fromkeys(list(AttentionMetric)[:-1], MAX_AGE),
    )

    assert result.status is AttentionStatus.UNKNOWN
    assert (AttentionMetric.QUOTE_VOLUME.value, "duplicate_current") in result.missingness
    assert (AttentionMetric.FUNDING_RATE.value, "missing_freshness_policy") in result.missingness
