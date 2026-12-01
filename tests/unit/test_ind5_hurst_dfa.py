"""Unit test và thử nghiệm BT-1 cho IND-5 (CRY-73): Hurst (DFA) bổ sung ER40 của H06."""

from __future__ import annotations

import math
import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from trading_bot.application.backtest import (
    BacktestRunner,
    EvaluationReport,
    ReplayManifest,
    ReplayObservation,
)
from trading_bot.domain.learning.evaluation import EvaluationTrade
from trading_bot.domain.market.feature_snapshot import (
    EXTRA_FEATURE_REGISTRY,
    FeatureCalculator,
    FeatureSettings,
)
from trading_bot.domain.market.features import (
    HURST_DFA_FORMULA_VERSION,
    efficiency_ratio,
    hurst_dfa,
)
from trading_bot.domain.market.models import MarketSnapshot, OHLCVBar
from trading_bot.domain.strategy.contracts import (
    DecisionSnapshot,
    FeatureObservation,
    MarketSeries,
    SeriesQuality,
)


def _synthetic_bars(closes: list[float], *, interval_minutes: int = 15) -> MarketSnapshot:
    start = datetime(2026, 10, 1, 0, 0, tzinfo=UTC)
    bars: list[OHLCVBar] = []
    for idx, close_val in enumerate(closes):
        open_time = start + timedelta(minutes=interval_minutes * idx)
        close_time = open_time + timedelta(minutes=interval_minutes)
        prev = closes[idx - 1] if idx > 0 else close_val
        high_val = max(prev, close_val) * 1.002
        low_val = min(prev, close_val) * 0.998
        bars.append(
            OHLCVBar(
                symbol="BTCUSDT",
                timeframe=f"{interval_minutes}m",
                open_time=open_time,
                close_time=close_time,
                available_at=close_time,
                received_at=close_time,
                event_at=close_time,
                open=Decimal(f"{prev:.6f}"),
                high=Decimal(f"{high_val:.6f}"),
                low=Decimal(f"{low_val:.6f}"),
                close=Decimal(f"{close_val:.6f}"),
                volume=Decimal("100.0"),
                is_closed=True,
                source="qa_synthetic",
            )
        )
    return MarketSnapshot(as_of=bars[-1].available_at, bars=tuple(bars))


def test_hurst_dfa_distinguishes_mean_reverting_random_and_persistent_series() -> None:
    # 1. Chuỗi hồi quy trung bình (anti-persistent: dao động luân phiên quanh 100)
    mean_rev_closes = [100.0]
    for idx in range(1, 140):
        step = -0.012 if idx % 2 == 0 else 0.012
        mean_rev_closes.append(mean_rev_closes[-1] * math.exp(step))

    # 2. Chuỗi bám xu hướng (persistent: AR(1) dương mạnh r_t = 0.85 r_{t-1} + eps)
    rng_p = random.Random(42)
    persistent_closes = [100.0]
    r_prev = 0.005
    for _ in range(139):
        r_prev = 0.85 * r_prev + rng_p.gauss(0.001, 0.002)
        persistent_closes.append(persistent_closes[-1] * math.exp(r_prev))

    # 3. Chuỗi bước ngẫu nhiên (random walk)
    rng_rw = random.Random(7)
    rw_closes = [100.0]
    for _ in range(199):
        rw_closes.append(rw_closes[-1] * math.exp(rng_rw.gauss(0.0, 0.005)))

    h_mr = hurst_dfa(mean_rev_closes, period=100)[-1]
    h_pers = hurst_dfa(persistent_closes, period=100)[-1]
    h_rw = hurst_dfa(rw_closes, period=100)[-1]

    assert h_mr is not None
    assert h_mr < 0.45
    assert h_pers is not None
    assert h_pers > 0.55
    assert h_rw is not None
    assert 0.35 <= h_rw <= 0.65
    assert h_mr < h_rw < h_pers


def test_hurst_dfa_warmup_and_validation() -> None:
    closes = [100.0 + idx * 0.1 for idx in range(100)]
    series_100 = hurst_dfa(closes, period=100)
    assert all(val is None for val in series_100)

    series_101 = hurst_dfa([*closes, 110.1], period=100)
    assert series_101[-1] is not None
    assert series_101[-2] is None

    with pytest.raises(ValueError, match="16"):
        hurst_dfa(closes, period=10)


def test_feature_calculator_opt_in_hurst_dfa_100_with_version_and_no_default_drift() -> None:
    spec = EXTRA_FEATURE_REGISTRY["hurst_dfa_100"]
    assert spec.formula_version == HURST_DFA_FORMULA_VERSION

    closes = [100.0 * math.exp(0.003 * ((-1) ** idx)) for idx in range(105)]
    snapshot = _synthetic_bars(closes)
    event_ids = [f"evt-{idx}" for idx in range(len(snapshot.bars))]
    ws_id = uuid4()

    default_settings = FeatureSettings(
        expected_interval=timedelta(minutes=15),
        max_event_age=timedelta(minutes=30),
        code_hash="ind5-test",
    )
    opt_in_settings = FeatureSettings(
        expected_interval=timedelta(minutes=15),
        max_event_age=timedelta(minutes=30),
        code_hash="ind5-test",
        extra_features=("hurst_dfa_100",),
    )

    default_snap = FeatureCalculator(default_settings).calculate(
        snapshot, workspace_id=ws_id, input_event_ids=event_ids
    )
    opt_in_snap = FeatureCalculator(opt_in_settings).calculate(
        snapshot, workspace_id=ws_id, input_event_ids=event_ids
    )

    assert "hurst_dfa_100" not in default_snap.features
    assert opt_in_snap.features["hurst_dfa_100"] is not None
    assert opt_in_snap.schema_hash != default_snap.schema_hash


def test_bt1_evaluates_h06_er40_with_hurst_dfa_filter_before_rule_change() -> None:
    """Thử nghiệm qua BT-1: lọc thêm H_DFA < 0.50 giúp loại bớt pha xu hướng giả hồi quy."""
    # Giai đoạn 1: 110 nến dao động hồi quy (mean-reverting -> có lợi thế cho H06)
    mr_closes = [100.0]
    for idx in range(1, 110):
        mr_closes.append(mr_closes[-1] * math.exp(0.012 if idx % 2 else -0.012))

    # Giai đoạn 2: 110 nến xu hướng bền vững có nhiễu nhỏ (persistent -> H06 dễ bị kẹt)
    rng = random.Random(123)
    trend_closes = [100.0]
    r_prev = 0.006
    for _ in range(109):
        r_prev = 0.85 * r_prev + rng.gauss(0.001, 0.0015)
        trend_closes.append(trend_closes[-1] * math.exp(r_prev))

    ws_id = uuid4()
    settings = FeatureSettings(
        expected_interval=timedelta(minutes=15),
        max_event_age=timedelta(minutes=30),
        code_hash="ind5-test",
        ema_periods=(20,),
        warmup_multiplier=1,
        extra_features=("hurst_dfa_100",),
    )
    calc = FeatureCalculator(settings)
    snap_mr = _synthetic_bars(mr_closes)
    snap_tr = _synthetic_bars(trend_closes)
    feat_mr = calc.calculate(
        snap_mr, workspace_id=ws_id, input_event_ids=[f"mr-{i}" for i in range(len(mr_closes))]
    )
    feat_tr = calc.calculate(
        snap_tr, workspace_id=ws_id, input_event_ids=[f"tr-{i}" for i in range(len(trend_closes))]
    )
    h_mr = feat_mr.features["hurst_dfa_100"]
    h_tr = feat_tr.features["hurst_dfa_100"]
    er_mr = efficiency_ratio(mr_closes, 40)[-1]
    assert h_mr is not None
    assert h_tr is not None
    assert er_mr is not None

    t0 = snap_mr.as_of
    t1 = t0 + timedelta(minutes=15)

    def _decision_snapshot(
        snap_id: str,
        at: datetime,
        mkt: MarketSnapshot,
        feat_snap,
    ) -> DecisionSnapshot:
        h_val = feat_snap.features["hurst_dfa_100"]
        assert h_val is not None
        return DecisionSnapshot(
            symbol="BTCUSDT",
            decision_time=at,
            snapshot_id=snap_id,
            series=(
                MarketSeries(
                    timeframe="15m",
                    bars=mkt.bars,
                    quality=SeriesQuality.READY,
                    expected_interval=timedelta(minutes=15),
                    max_event_age=timedelta(minutes=30),
                    backfill_complete=True,
                ),
            ),
            features=(
                FeatureObservation(
                    name="hurst_dfa_100",
                    timeframe="15m",
                    value=Decimal(f"{h_val:.6f}"),
                    available_at=at,
                    feature_id="hurst_dfa_100@15m",
                    previous_value=None,
                ),
            ),
            position_is_flat=True,
            feature_snapshots=(feat_snap,),
        )

    observations = (
        ReplayObservation(
            event_id="obs-mr",
            event_at=t0,
            available_at=t0,
            snapshot=_decision_snapshot("obs-mr", t0, snap_mr, feat_mr),
        ),
        ReplayObservation(
            event_id="obs-tr",
            event_at=t1,
            available_at=t1,
            snapshot=_decision_snapshot("obs-tr", t1, snap_tr, feat_tr),
        ),
    )

    def _manifest(trial_idx: int, param_hash: str) -> ReplayManifest:
        return ReplayManifest(
            dataset_hash="a" * 64,
            range_start=t0,
            range_end=t1 + timedelta(minutes=30),
            settings_version_id=str(uuid4()),
            risk_profile_version_id=str(uuid4()),
            strategy_release_id="h06-v2",
            strategy_content_hash="b" * 64,
            feature_schema_hash=feat_mr.schema_hash,
            fill_model_version="next_bar_with_adverse_costs",
            pipeline_content_hash="c" * 64,
            cost_assumptions=(("fee_bps", "4"), ("slippage_bps", "5")),
            parameter_family_hash=param_hash,
            trial_count=2,
            trial_index=trial_idx,
            seed=1,
        )

    def _make_evaluator(*, use_hurst_filter: bool):
        def _eval(snapshot: DecisionSnapshot) -> EvaluationTrade | None:
            h_obs = snapshot.features[0]
            h_val = float(h_obs.value)
            if use_hurst_filter and h_val >= 0.50:
                return None
            is_mr = snapshot.snapshot_id == "obs-mr"
            return EvaluationTrade(
                trade_id=snapshot.snapshot_id,
                opened_at=snapshot.decision_time,
                closed_at=snapshot.decision_time + timedelta(minutes=15),
                gross_pnl=Decimal("1.5") if is_mr else Decimal("-1.0"),
                fees=Decimal("0.05"),
                funding=Decimal("0"),
                slippage=Decimal("0.05"),
                exposure=Decimal("100"),
                risk_amount=Decimal("1"),
            )

        return _eval

    runner = BacktestRunner()
    baseline = runner.run(
        observations,
        manifest=_manifest(0, "d" * 64),
        evaluator=_make_evaluator(use_hurst_filter=False),
    )
    filtered = runner.run(
        observations,
        manifest=_manifest(1, "e" * 64),
        evaluator=_make_evaluator(use_hurst_filter=True),
    )

    assert isinstance(baseline, EvaluationReport)
    assert isinstance(filtered, EvaluationReport)
    assert baseline.trade_count == 2
    assert filtered.trade_count == 1
    assert filtered.net_pnl > baseline.net_pnl
