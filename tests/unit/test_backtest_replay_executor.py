from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from tests.fixtures.sig4_runtime_replay import DAY, build_sig4_bundle
from tests.unit.test_backtest_dataset_replay_observations import bundle

from trading_bot.application.backtest_dataset_funding import ReplayFundingSeries
from trading_bot.application.backtest_dataset_replay_bundle import (
    build_backtest_dataset_replay_bundle,
)
from trading_bot.application.backtest_dataset_replay_observations import (
    build_backtest_dataset_replay_observations,
)
from trading_bot.application.backtest_replay_executor import build_backtest_replay_plan
from trading_bot.application.backtest_replay_jobs import BacktestReplayJobSubmission
from trading_bot.application.backtest_sensitivity import (
    SensitivityScenario,
    _manifest_for_scenario,
)
from trading_bot.application.runtime_replay_evaluator import RuntimePaperReplayComparison
from trading_bot.domain.execution.funding import FundingSettlement
from trading_bot.domain.execution.paper import PaperExecutionGateway

JOB_ID = UUID("84fdc281-3db5-41fb-b4aa-8f2de1807ab9")


def _submission(source, *, release: str = "h01-v1", interval: str = "1h"):
    return BacktestReplayJobSubmission(
        bundle_hash=source.dataset_hash,
        strategy_release_id=release,
        execution_interval=interval,
        starting_equity=Decimal("10000"),
        per_trade_risk_fraction=Decimal("0.01"),
        fee_rate=Decimal("0.001"),
        slippage_rate=Decimal("0.002"),
        seed=17,
    )


def test_plan_pins_deterministic_manifest_and_explicit_paper_profile() -> None:
    source = bundle()
    first = build_backtest_replay_plan(
        WORKSPACE := source.workspace_id, JOB_ID, source, _submission(source)
    )
    second = build_backtest_replay_plan(WORKSPACE, JOB_ID, source, _submission(source))

    assert first.manifest == second.manifest
    assert first.manifest.dataset_hash == source.dataset_hash
    assert first.manifest.range_start == source.evaluation_start
    assert first.manifest.range_end == source.range_end
    assert first.manifest.strategy_release_id == "h01-v1"
    assert first.manifest.strategy_content_hash
    assert first.manifest.cost_assumptions == (
        ("adverse_funding_per_unit", "0"),
        ("entry_fee_rate", "0.001"),
        ("entry_slippage_rate", "0.002"),
        ("exit_fee_rate", "0.001"),
        ("exit_slippage_rate", "0.002"),
        ("spread_rate", "0"),
    )
    assert first.manifest.seed == 17


def test_executor_uses_only_one_base_scenario_and_matching_paper_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = bundle()
    request = _submission(source)
    plan = build_backtest_replay_plan(source.workspace_id, JOB_ID, source, request)
    comparison = RuntimePaperReplayComparison.__new__(RuntimePaperReplayComparison)
    captured: dict[str, object] = {}

    def fake_run(
        replay_bundle,
        manifest,
        *,
        strategies,
        execution_interval,
        context_seed_factory,
        gateway_factory,
        scenarios,
        progress_callback,
        cancel_requested,
        max_bars_per_timeframe,
        exit_override,
    ):
        captured["max_bars_per_timeframe"] = max_bars_per_timeframe
        captured["exit_override"] = exit_override
        captured.update(
            replay_bundle=replay_bundle,
            manifest=manifest,
            strategies=strategies,
            execution_interval=execution_interval,
            context_seed_factory=context_seed_factory,
            gateway_factory=gateway_factory,
            scenarios=scenarios,
            progress_callback=progress_callback,
            cancel_requested=cancel_requested,
        )
        return comparison

    monkeypatch.setattr(
        "trading_bot.application.backtest_replay_executor.run_backtest_dataset_runtime_replay",
        fake_run,
    )

    assert plan.executor(source, plan.manifest) is comparison
    assert captured["replay_bundle"] is source
    assert captured["manifest"] == plan.manifest
    assert captured["execution_interval"] == "1h"
    assert captured["max_bars_per_timeframe"] == 768
    assert captured["scenarios"] == (SensitivityScenario("base", "BASE"),)
    assert captured["progress_callback"] is None
    assert captured["cancel_requested"] is None

    def progress_callback(completed: int, total: int) -> None:
        captured["progress"] = (completed, total)

    def cancel_requested() -> bool:
        return False

    assert (
        plan.executor(
            source,
            plan.manifest,
            progress_callback=progress_callback,
            cancel_requested=cancel_requested,
        )
        is comparison
    )
    assert captured["progress_callback"] is progress_callback
    assert captured["cancel_requested"] is cancel_requested

    renewed_bundle = replace(
        source,
        components=tuple(
            replace(
                component,
                current_rights=replace(
                    component.current_rights,
                    checked_at=component.current_rights.checked_at + timedelta(seconds=1),
                    valid_until=component.current_rights.valid_until + timedelta(seconds=1),
                ),
            )
            for component in source.components
        ),
    )
    assert plan.executor(renewed_bundle, plan.manifest) is comparison
    assert captured["replay_bundle"] is renewed_bundle

    scenario = captured["scenarios"][0]
    seed = captured["context_seed_factory"](scenario, plan.manifest)
    assert seed.published_settings.settings.runtime.mode == "PAPER"
    assert seed.published_settings.settings.paper_execution.starting_equity == Decimal("10000")
    assert seed.published_settings.settings.strategy.default_release == "h01-v1"
    assert seed.account.is_known is True
    assert seed.account.equity == Decimal("10000")
    assert seed.risk_state.is_known is True
    assert seed.risk_state.open_exposures == ()
    assert seed.risk_state.pending_reservation_count == 0
    assert seed.planner_settings.limits.per_trade_risk_fraction == Decimal("0.01")
    assert seed.cost_model.entry_fee_rate == seed.cost_model.exit_fee_rate == Decimal("0.001")
    assert (
        seed.cost_model.entry_slippage_rate
        == seed.cost_model.exit_slippage_rate
        == Decimal("0.002")
    )

    gateway = captured["gateway_factory"](scenario, plan.manifest)
    assert isinstance(gateway, PaperExecutionGateway)
    assert gateway.policy.fee_rate == Decimal("0.001")
    assert gateway.policy.slippage_rate == Decimal("0.002")
    assert gateway.policy.spread_rate == Decimal("0")


def test_executor_wires_spread_and_funding_cost_stress_scenarios(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = bundle()
    funding = ReplayFundingSeries(
        source="BINANCE_USDM_REST",
        symbol=raw.symbol,
        window_start=raw.evaluation_start - timedelta(hours=1),
        window_end=raw.range_end,
        as_of=raw.range_end + timedelta(hours=1),
        settlements=(
            FundingSettlement(
                raw.symbol,
                raw.evaluation_start + timedelta(hours=1),
                Decimal("0.001"),
                Decimal("100"),
            ),
        ),
    )
    source = build_backtest_dataset_replay_bundle(raw.components, funding=funding)
    request = replace(
        _submission(source),
        spread_stress_rate=Decimal("0.001"),
        funding_cost_multiplier=Decimal("2"),
    )
    plan = build_backtest_replay_plan(source.workspace_id, JOB_ID, source, request)
    comparison = RuntimePaperReplayComparison.__new__(RuntimePaperReplayComparison)
    captured: dict[str, object] = {}

    def fake_run(replay_bundle, replay_manifest, **kwargs):
        captured.update(kwargs)
        return comparison

    monkeypatch.setattr(
        "trading_bot.application.backtest_replay_executor.run_backtest_dataset_runtime_replay",
        fake_run,
    )

    assert plan.executor(source, plan.manifest) is comparison
    scenarios = captured["scenarios"]
    assert isinstance(scenarios, tuple)
    assert tuple(item.scenario_id for item in scenarios) == (
        "base",
        "combined-cost-stress",
        "funding-stress",
        "spread-stress",
    )
    context_factory = captured["context_seed_factory"]
    gateway_factory = captured["gateway_factory"]
    assert callable(context_factory)
    assert callable(gateway_factory)
    for index, scenario in enumerate(scenarios):
        child_manifest = _manifest_for_scenario(
            plan.manifest,
            scenario,
            trial_index=index,
            trial_count=len(scenarios),
        )
        context = context_factory(scenario, child_manifest)
        gateway = gateway_factory(scenario, child_manifest)
        assumptions = dict(child_manifest.cost_assumptions)
        if scenario.scenario_id in {"spread-stress", "combined-cost-stress"}:
            assert gateway.policy.spread_rate == Decimal("0.001")
            assert gateway.policy.slippage_rate == Decimal("0.002")
            assert context.cost_model.entry_slippage_rate == Decimal("0.003")
            assert assumptions["entry_slippage_rate"] == "0.003"
        if scenario.scenario_id in {"funding-stress", "combined-cost-stress"}:
            assert context.funding_cost_multiplier == Decimal("2")
            assert assumptions["funding_cost_multiplier"] == "2"


def test_executor_rejects_funding_stress_when_bundle_has_no_funding_history() -> None:
    source = bundle()
    request = replace(
        _submission(source),
        funding_cost_multiplier=Decimal("2"),
    )
    plan = build_backtest_replay_plan(source.workspace_id, JOB_ID, source, request)

    comparison = plan.executor(source, plan.manifest)

    assert tuple(run.sensitivity_run.scenario.scenario_id for run in comparison.runs) == (
        "base",
        "funding-stress",
    )
    rejected = comparison.runs[1].sensitivity_run.result
    assert rejected.reason_code == "INSUFFICIENT_DATA"


@pytest.mark.parametrize(("funding_rate", "multiplier"), [("-0.0001", 2), ("0.0001", 1)])
def test_executor_funding_stress_scales_debits_but_keeps_credits(
    funding_rate: str, multiplier: int
) -> None:
    source = build_sig4_bundle(bundle().workspace_id)
    funding_times = (DAY + timedelta(hours=10, minutes=10), DAY + timedelta(hours=10, minutes=15))
    funding = ReplayFundingSeries(
        source="BINANCE_USDM_REST",
        symbol=source.symbol,
        window_start=source.evaluation_start,
        window_end=source.range_end,
        as_of=source.range_end,
        settlements=tuple(
            FundingSettlement(source.symbol, at, Decimal(funding_rate), Decimal("100"))
            for at in funding_times
        ),
    )
    funded = build_backtest_dataset_replay_bundle(source.components, funding=funding)
    request = BacktestReplayJobSubmission(
        bundle_hash=funded.dataset_hash,
        strategy_release_id="h18-v1",
        execution_interval="5m",
        starting_equity=Decimal("10000"),
        per_trade_risk_fraction=Decimal("0.01"),
        fee_rate=Decimal("0.0005"),
        slippage_rate=Decimal("0"),
        seed=17,
        funding_cost_multiplier=Decimal("2"),
    )
    plan = build_backtest_replay_plan(funded.workspace_id, JOB_ID, funded, request)

    comparison = plan.executor(funded, plan.manifest)

    assert comparison.is_complete
    base, stressed = comparison.runs
    assert base.sensitivity_run.scenario.scenario_id == "base"
    assert stressed.sensitivity_run.scenario.scenario_id == "funding-stress"
    (base_trade,) = base.trade_outcomes
    (stressed_trade,) = stressed.trade_outcomes
    assert base_trade.funding != 0
    assert base_trade.funding * multiplier == stressed_trade.funding


def test_plan_rejects_workspace_hash_and_required_timeframe_mismatch() -> None:
    source = bundle()
    request = _submission(source)
    with pytest.raises(ValueError, match="workspace"):
        build_backtest_replay_plan(UUID(int=0), JOB_ID, source, request)

    wrong_hash = replace(request, bundle_hash="a" * 64)
    with pytest.raises(ValueError, match="hash"):
        build_backtest_replay_plan(source.workspace_id, JOB_ID, source, wrong_hash)

    incomplete = bundle(timeframes=("1h",))
    with pytest.raises(ValueError, match="4h"):
        build_backtest_replay_plan(
            incomplete.workspace_id,
            JOB_ID,
            incomplete,
            _submission(incomplete),
        )


def test_plan_rejects_execution_interval_not_in_bundle() -> None:
    source = bundle()
    with pytest.raises(ValueError, match="execution interval"):
        build_backtest_replay_plan(
            source.workspace_id,
            JOB_ID,
            source,
            _submission(source, interval="15m"),
        )


def test_plan_accepts_supported_lower_timeframe_execution_interval() -> None:
    source = bundle(timeframes=("1m", "1h", "4h"))
    request = _submission(source, interval="1m")

    plan = build_backtest_replay_plan(source.workspace_id, JOB_ID, source, request)

    assert plan.manifest.dataset_hash == source.dataset_hash
    assert plan.manifest.range_start == source.evaluation_start


def test_h03_missing_quote_volume_does_not_create_a_trade() -> None:
    source = bundle(timeframes=("1h",), missing_quote_volume=True)
    request = _submission(source, release="h03-v1")
    plan = build_backtest_replay_plan(
        source.workspace_id,
        JOB_ID,
        source,
        request,
    )
    observations = build_backtest_dataset_replay_observations(source, strategy_release_id="h03-v1")

    assert observations
    assert all(item.snapshot.get_series("1h").quote_volumes is None for item in observations)
    comparison = plan.executor(source, plan.manifest)
    assert comparison.is_complete
    assert comparison.runs[0].sensitivity_run.result.trade_count == 0


def test_strategy_parameters_pin_profile_and_family_hash() -> None:
    """AI-3: tham số H03 vào profile/family hash; không tham số thì hash giữ như cũ."""
    source = bundle(timeframes=("1m", "1h"))
    base = _submission(source, release="h03-v3-1h")
    variant = replace(base, strategy_parameters=(("donchian_lookback", 30),))
    other = replace(base, strategy_parameters=(("donchian_lookback", 40),))

    plan_base = build_backtest_replay_plan(source.workspace_id, JOB_ID, source, base)
    plan_variant = build_backtest_replay_plan(source.workspace_id, JOB_ID, source, variant)
    plan_other = build_backtest_replay_plan(source.workspace_id, JOB_ID, source, other)

    hashes = {plan.manifest.parameter_family_hash for plan in (plan_base, plan_variant, plan_other)}
    assert len(hashes) == 3
    assert plan_base.manifest.settings_version_id != plan_variant.manifest.settings_version_id
    again = build_backtest_replay_plan(source.workspace_id, JOB_ID, source, variant)
    assert again.manifest == plan_variant.manifest


def test_submission_rejects_unknown_strategy_parameter() -> None:
    source = bundle(timeframes=("1m", "1h"))
    with pytest.raises(ValueError, match="not_a_parameter|tham số"):
        replace(
            _submission(source, release="h03-v3-1h"),
            strategy_parameters=(("not_a_parameter", 5),),
        )


def test_bt1_paper_cost_profile_leverage_and_trial_count_propagate_to_manifest() -> None:
    """BT-1: spread, funding, đòn bẩy và trial_count được ghim vào manifest và context."""
    source = bundle()
    submission = BacktestReplayJobSubmission(
        bundle_hash=source.dataset_hash,
        strategy_release_id="h01-v1",
        execution_interval="1h",
        starting_equity=Decimal("10000"),
        per_trade_risk_fraction=Decimal("0.01"),
        fee_rate=Decimal("0.0005"),
        slippage_rate=Decimal("0.0002"),
        seed=17,
        spread_rate=Decimal("0.0003"),
        adverse_funding_rate=Decimal("0.0001"),
        leverage=Decimal("3"),
        trial_count=8,
        trial_index=2,
    )
    payload = submission.to_payload()
    assert BacktestReplayJobSubmission.from_payload(payload) == submission

    plan = build_backtest_replay_plan(source.workspace_id, JOB_ID, source, submission)
    assert plan.manifest.trial_count == 8
    assert plan.manifest.trial_index == 2
    assumptions = dict(plan.manifest.cost_assumptions)
    assert assumptions["spread_rate"] == "0.0003"
    assert assumptions["adverse_funding_rate"] == "0.0001"
    assert assumptions["leverage"] == "3"


def test_bt1_walk_forward_h0x_runs_folds_discounts_trials_and_flags_small_sample() -> None:
    """BT-1: walk-forward H0x chạy OOS theo fold, chiết khấu theo trial_count, báo chưa đủ mẫu."""
    from tests.unit.test_expanded_walkforward_portfolio import (
        _build_multi_regime_bundle_for_release,
    )

    from trading_bot.application.backtest_walkforward import (
        multiple_testing_haircut,
        run_h0x_walk_forward,
    )

    source, _ = _build_multi_regime_bundle_for_release("h04-v1", symbol="BTCUSDT", seed=42)
    submission = BacktestReplayJobSubmission(
        bundle_hash=source.dataset_hash,
        strategy_release_id="h04-v1",
        execution_interval="15m",
        starting_equity=Decimal("10000"),
        per_trade_risk_fraction=Decimal("0.01"),
        fee_rate=Decimal("0.0005"),
        slippage_rate=Decimal("0.0002"),
        seed=17,
        spread_rate=Decimal("0.0002"),
        adverse_funding_rate=Decimal("0.0001"),
        leverage=Decimal("2"),
        trial_count=5,
        trial_index=0,
    )
    report = run_h0x_walk_forward(
        source.workspace_id,
        JOB_ID,
        source,
        submission,
        folds=3,
        embargo=timedelta(0),
    )
    assert len(report.folds) == 3
    assert report.trial_count == 5
    assert report.haircut_factor == multiple_testing_haircut(5)
    assert report.haircut_factor < Decimal("1")
    assert report.sample_status == "INSUFFICIENT_SAMPLE"
    assert report.has_enough_samples is False
    assert report.metrics.confidence_interval is None
    assert "Chưa đủ mẫu" in report.metrics.caveat_vi
