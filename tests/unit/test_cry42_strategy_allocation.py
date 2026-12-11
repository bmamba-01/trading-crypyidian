"""Kiểm thử đơn vị PF-1 (CRY-42): phân bổ rủi ro cổ điển (Risk Parity / trần CVaR)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from trading_bot.application.backtest_walkforward import (
    WalkForwardBacktestReport,
    WalkForwardFoldOutcome,
)
from trading_bot.domain.learning.evaluation import EvaluationMetrics
from trading_bot.domain.portfolio.strategy_allocation import (
    AllocationConstraints,
    StrategyReturnSeries,
    allocate_strategy_risk_parity,
    build_return_series_from_walkforward,
)
from trading_bot.domain.risk.correlation_groups import (
    CRYPTO_L1_MAJORS,
    CRYPTO_MEME,
    CorrelationGroupPolicy,
    CorrelationGroupSpec,
)


def _sample_series() -> tuple[StrategyReturnSeries, StrategyReturnSeries, StrategyReturnSeries]:
    # H01: biến động thấp, lợi suất ổn định
    h01 = StrategyReturnSeries(
        strategy_id="H01",
        returns=(
            Decimal("0.012"),
            Decimal("0.008"),
            Decimal("-0.004"),
            Decimal("0.010"),
            Decimal("0.006"),
            Decimal("-0.005"),
            Decimal("0.011"),
            Decimal("0.009"),
            Decimal("-0.003"),
            Decimal("0.007"),
            Decimal("0.010"),
            Decimal("-0.002"),
        ),
        symbols=("BTCUSDT",),
    )
    # H03: biến động trung bình, có pha đảo chiều
    h03 = StrategyReturnSeries(
        strategy_id="H03",
        returns=(
            Decimal("-0.006"),
            Decimal("0.022"),
            Decimal("0.015"),
            Decimal("-0.018"),
            Decimal("0.019"),
            Decimal("0.012"),
            Decimal("-0.011"),
            Decimal("0.016"),
            Decimal("0.009"),
            Decimal("-0.014"),
            Decimal("0.020"),
            Decimal("0.008"),
        ),
        symbols=("ETHUSDT",),
    )
    # H06: biến động cao hơn (meme / mean reversion biên rộng)
    h06 = StrategyReturnSeries(
        strategy_id="H06",
        returns=(
            Decimal("0.035"),
            Decimal("-0.032"),
            Decimal("0.028"),
            Decimal("0.024"),
            Decimal("-0.041"),
            Decimal("0.031"),
            Decimal("-0.029"),
            Decimal("0.036"),
            Decimal("0.018"),
            Decimal("-0.035"),
            Decimal("0.025"),
            Decimal("0.022"),
        ),
        symbols=("DOGEUSDT",),
    )
    return h01, h03, h06


def test_risk_parity_equalizes_risk_contributions_and_avoids_quantum_labels() -> None:
    """Risk parity cổ điển cân bằng rủi ro và giảm trọng số cho H06 biến động cao."""
    series = _sample_series()
    constraints = AllocationConstraints(
        min_weight=Decimal("0.05"),
        max_weight=Decimal("0.80"),
        cvar_alpha=Decimal("0.90"),
    )

    result_a = allocate_strategy_risk_parity(series, constraints=constraints)
    result_b = allocate_strategy_risk_parity(series, constraints=constraints)

    assert result_a == result_b
    assert result_a.converged is True
    assert "quantum" not in result_a.method.lower()
    assert all("quantum" not in code.lower() for code in result_a.reason_codes)

    assert sum(result_a.weights.values()) == pytest.approx(Decimal("1"), abs=Decimal("1e-5"))
    # Chiến lược ít biến động hơn (H01) nhận trọng số lớn hơn chiến lược biến động cao (H06)
    assert result_a.weights["H01"] > result_a.weights["H03"] > result_a.weights["H06"]

    # Đóng góp rủi ro tiến gần 1/3 cho mỗi chiến lược
    for sid in ("H01", "H03", "H06"):
        assert result_a.risk_contributions[sid] == pytest.approx(
            Decimal("0.333333"), abs=Decimal("0.02")
        )


def test_bt1_walkforward_report_converts_to_return_series() -> None:
    """Tích hợp BT-1: chuyển WalkForwardBacktestReport thành StrategyReturnSeries."""
    now = datetime(2026, 11, 1, tzinfo=UTC)
    report = WalkForwardBacktestReport(
        strategy_release_id="h01-v1",
        trial_count=4,
        haircut_factor=Decimal("0.647"),
        folds=(
            WalkForwardFoldOutcome(
                fold_index=0,
                test_start=now,
                test_end=now,
                observation_count=100,
                trade_count=10,
                net_pnl=Decimal("120"),
                expectancy=Decimal("12"),
                max_drawdown=Decimal("40"),
            ),
            WalkForwardFoldOutcome(
                fold_index=1,
                test_start=now,
                test_end=now,
                observation_count=100,
                trade_count=12,
                net_pnl=Decimal("-30"),
                expectancy=Decimal("-2.5"),
                max_drawdown=Decimal("50"),
            ),
            WalkForwardFoldOutcome(
                fold_index=2,
                test_start=now,
                test_end=now,
                observation_count=100,
                trade_count=11,
                net_pnl=Decimal("80"),
                expectancy=Decimal("7.2"),
                max_drawdown=Decimal("35"),
            ),
        ),
        metrics=EvaluationMetrics(
            observation_count=300,
            usable_observation_count=300,
            trade_count=33,
            coverage=1.0,
            trade_frequency=0.11,
            gross_pnl=Decimal("200"),
            net_pnl=Decimal("170"),
            fees=Decimal("20"),
            funding=Decimal("5"),
            slippage=Decimal("5"),
            expectancy=Decimal("5.15"),
            max_drawdown=Decimal("50"),
            average_exposure=Decimal("500"),
            confidence_interval=None,
            caveat_vi="BT-1 sample",
        ),
        discounted_expectancy=Decimal("3.33"),
        sample_status="OK",
    )

    series = build_return_series_from_walkforward(
        "h01",
        report,
        base_capital=Decimal("1000"),
        symbols=("BTCUSDT",),
    )

    assert series.strategy_id == "H01"
    assert series.returns == (Decimal("0.12"), Decimal("-0.03"), Decimal("0.08"))
    assert series.trial_count == 4
    assert series.sample_status == "OK"


def test_risk1_correlation_group_cap_limits_combined_group_weight() -> None:
    """Tích hợp RISK-1: tổng trọng số của nhóm CRYPTO_L1_MAJORS không vượt trần nhóm."""
    h01, h03, h06 = _sample_series()
    policy = CorrelationGroupPolicy(
        groups=(
            CorrelationGroupSpec(
                group_id=CRYPTO_L1_MAJORS,
                symbols=("BTCUSDT", "ETHUSDT"),
            ),
            CorrelationGroupSpec(
                group_id=CRYPTO_MEME,
                symbols=("DOGEUSDT",),
            ),
        )
    )
    constraints = AllocationConstraints(
        min_weight=Decimal("0.05"),
        max_weight=Decimal("0.85"),
        correlation_policy=policy,
        group_weight_caps={CRYPTO_L1_MAJORS: Decimal("0.55")},
    )

    result = allocate_strategy_risk_parity((h01, h03, h06), constraints=constraints)

    l1_total = result.effective_weights["H01"] + result.effective_weights["H03"]
    assert l1_total <= Decimal("0.550001")
    assert result.group_exposures[CRYPTO_L1_MAJORS] <= Decimal("0.550001")
    assert result.effective_weights["H06"] >= Decimal("0.449999")


def test_cvar_cap_reduces_tail_risk_and_reserves_cash_when_needed() -> None:
    """Trần CVaR hạ rủi ro đuôi hoặc giữ dự trữ tiền mặt fail-closed khi đuôi lỗ vượt ngưỡng."""
    series = _sample_series()

    # Trường hợp 1: trần CVaR vừa phải — dịch chuyển trọng số hoặc giữ tiền mặt
    moderate = allocate_strategy_risk_parity(
        series,
        constraints=AllocationConstraints(
            min_weight=Decimal("0.05"),
            max_weight=Decimal("0.90"),
            cvar_alpha=Decimal("0.90"),
            max_portfolio_cvar=Decimal("0.0006"),
        ),
    )
    assert moderate.cvar_cap_triggered is True
    assert moderate.effective_cvar <= Decimal("0.000601")

    # Trường hợp 2: khi mọi chiến lược đều có pha lỗ đồng thời vượt trần, phải giữ dự trữ tiền mặt
    crash_series = (
        StrategyReturnSeries(
            strategy_id="H01",
            returns=(Decimal("-0.04"), Decimal("0.01"), Decimal("0.02"), Decimal("0.01")),
        ),
        StrategyReturnSeries(
            strategy_id="H03",
            returns=(Decimal("-0.05"), Decimal("0.02"), Decimal("0.01"), Decimal("0.02")),
        ),
    )
    strict = allocate_strategy_risk_parity(
        crash_series,
        constraints=AllocationConstraints(
            min_weight=Decimal("0.10"),
            max_weight=Decimal("0.90"),
            cvar_alpha=Decimal("0.75"),
            max_portfolio_cvar=Decimal("0.02"),
        ),
    )
    assert strict.cvar_cap_triggered is True
    assert strict.capital_utilization_factor < Decimal("1")
    assert strict.cash_reserve_fraction == Decimal("1") - strict.capital_utilization_factor
    assert strict.effective_cvar <= Decimal("0.020001")
    assert "CVAR_CAP_CASH_RESERVE_APPLIED" in strict.reason_codes


def test_allocation_rejects_invalid_inputs() -> None:
    """Kiểm tra validate các tham số đầu vào bất hợp lệ."""
    h01, h03, _ = _sample_series()
    short = StrategyReturnSeries(strategy_id="H06", returns=(Decimal("0.01"), Decimal("0.02")))

    with pytest.raises(ValueError, match="độ dài"):
        allocate_strategy_risk_parity((h01, h03, short))

    with pytest.raises(ValueError, match="cvar_alpha"):
        AllocationConstraints(cvar_alpha=Decimal("1.0"))

    with pytest.raises(ValueError, match="tối thiểu"):
        allocate_strategy_risk_parity(
            (h01, h03),
            constraints=AllocationConstraints(
                min_weight=Decimal("0.60"), max_weight=Decimal("0.90")
            ),
        )
