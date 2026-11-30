"""4 rule chiến lược Futures/Microstructure H10, H12, H13 và H14 (WP-07B).

Tách khỏi các module rule cũ để tuyệt đối không làm thay đổi ``release_content_hash`` của
những bản phát hành đã có. Mọi rule ở trạng thái ``EXPERIMENTAL_UNVALIDATED`` và fail-closed
khi thiếu feature point-in-time hoặc vượt ngưỡng độ trễ/spread.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from trading_bot.domain.market.diff_depth_book import (
    FEATURE_L2_BOOK_AGE_MS,
    FEATURE_L2_IMBALANCE_5,
    FEATURE_L2_SIGNED_FLOW_3S,
    FEATURE_L2_SPREAD_BPS,
    FEATURE_L2_SUSTAINED_SECONDS,
)
from trading_bot.domain.market.microstructure_features import (
    FEATURE_H10_FUNDING_ZSCORE,
    FEATURE_H10_OI_DELTA_ZSCORE,
    FEATURE_H12_OI_GROWTH,
    FEATURE_H12_TAKER_IMBALANCE,
    FEATURE_H13_CVD_LAG20,
    FEATURE_H13_CVD_SESSION,
    FEATURE_H13_SESSION_BAR_COUNT,
    compute_h13_cvd_features,
)
from trading_bot.domain.strategy.contracts import (
    DecisionSnapshot,
    FeatureObservation,
    FeatureQuality,
    NoTrade,
    StrategyCandidate,
    StrategySelection,
)
from trading_bot.domain.strategy.expanded_rules import (
    _build_candidate,
    _precheck,
    _ready_feature,
)
from trading_bot.domain.strategy.recipes import ExitRecipe
from trading_bot.domain.strategy.rules import release_content_hash


def _ready_float(
    snapshot: DecisionSnapshot, name: str, timeframe: str
) -> tuple[FeatureObservation, float] | None:
    """Trả về cặp ``(FeatureObservation, float)`` nếu feature sẵn sàng và có giá trị hữu hạn."""
    obs = _ready_feature(snapshot, name, timeframe)
    if obs is None or obs.value is None:
        return None
    return obs, obs.value


@dataclass(frozen=True, slots=True)
class H10FundingCrowdingReversalRule:
    """H10 — Đảo chiều quá tải funding cực trị có xác nhận `Δln(OI)` và phá cấu trúc 12 nến 1h."""

    strategy_id: str = "H10"
    release_id: str = "h10-v1"
    recipe: ExitRecipe = ExitRecipe(
        recipe_id="h10-exit-v1",
        stop_atr_multiple=2.0,
        take_profit_atr_multiple=3.0,
        opposite_signal_exit=True,
        max_hold_bars=24,
    )
    breakout_lookback: int = 12
    funding_z_threshold: float = 2.0
    oi_z_threshold: float = 1.0

    @property
    def content_hash(self) -> str:
        return release_content_hash(self)

    def evaluate(
        self, snapshot: DecisionSnapshot, settings: StrategySelection
    ) -> StrategyCandidate | NoTrade:
        series, err = _precheck(
            self.strategy_id,
            self.release_id,
            snapshot,
            settings,
            entry_timeframe="1h",
            min_bars=self.breakout_lookback + 1,
        )
        if err is not None:
            return err
        assert series is not None

        atr_pair = _ready_float(snapshot, "atr_14", "1h")
        zf_pair = _ready_float(snapshot, FEATURE_H10_FUNDING_ZSCORE, "1h")
        zo_pair = _ready_float(snapshot, FEATURE_H10_OI_DELTA_ZSCORE, "1h")
        if atr_pair is None or zf_pair is None or zo_pair is None:
            return NoTrade(
                strategy_id=self.strategy_id,
                code="FUNDING_OI_UNAVAILABLE",
                detail_vi=(
                    "Thiếu dữ liệu funding/OI z-score 30d hoặc ATR 1h tại thời điểm đánh giá."
                ),
            )

        atr_obs, atr_val = atr_pair
        zf_obs, zf = zf_pair
        zo_obs, zo = zo_pair
        bars = series.bars
        bar_t = bars[-1]
        window_prev = bars[-1 - self.breakout_lookback : -1]
        hh12 = max(float(b.high) for b in window_prev)
        ll12 = min(float(b.low) for b in window_prev)
        close_t = float(bar_t.close)

        if zf > self.funding_z_threshold and zo > self.oi_z_threshold and close_t < ll12:
            direction = "short"
        elif zf < -self.funding_z_threshold and zo > self.oi_z_threshold and close_t > hh12:
            direction = "long"
        else:
            return NoTrade(
                strategy_id=self.strategy_id,
                code="NO_SIGNAL",
                detail_vi=(
                    f"Chưa đạt đồng thuận funding crowding + OI + phá biên 12 nến "
                    f"(zf={zf:+.2f}, zo={zo:+.2f})."
                ),
            )

        return _build_candidate(
            rule=self,
            strategy_id=self.strategy_id,
            release_id=self.release_id,
            recipe=self.recipe,
            snapshot=snapshot,
            settings=settings,
            entry_bar=bar_t,
            direction=direction,
            atr_value=atr_val,
            valid_duration=timedelta(hours=1),
            evidence_features=(atr_obs, zf_obs, zo_obs),
            evidence_bars=(bar_t,),
            reason_code="H10_FUNDING_CROWDING_REVERSAL",
            detail_vi=(
                f"H10 Funding Crowding {direction.upper()}: zf={zf:+.2f}, zo={zo:+.2f} "
                f"xác nhận phá biên {self.breakout_lookback} nến 1h."
            ),
        )


@dataclass(frozen=True, slots=True)
class H12OiTakerBreakoutRule:
    """H12 — Phá biên 24 nến 15m xác nhận bằng tăng trưởng OI theo contract và Taker Imbalance."""

    strategy_id: str = "H12"
    release_id: str = "h12-v1"
    recipe: ExitRecipe = ExitRecipe(
        recipe_id="h12-exit-v1",
        stop_atr_multiple=2.0,
        trailing_atr_multiple=2.5,
        opposite_signal_exit=True,
        max_hold_bars=32,
    )
    breakout_lookback: int = 24
    min_oi_growth: float = 0.02
    min_taker_imbalance: float = 0.15

    @property
    def content_hash(self) -> str:
        return release_content_hash(self)

    def evaluate(
        self, snapshot: DecisionSnapshot, settings: StrategySelection
    ) -> StrategyCandidate | NoTrade:
        series, err = _precheck(
            self.strategy_id,
            self.release_id,
            snapshot,
            settings,
            entry_timeframe="15m",
            min_bars=self.breakout_lookback + 1,
        )
        if err is not None:
            return err
        assert series is not None

        atr_pair = _ready_float(snapshot, "atr_14", "15m")
        oi_pair = _ready_float(snapshot, FEATURE_H12_OI_GROWTH, "15m")
        ti_obs = _ready_feature(snapshot, FEATURE_H12_TAKER_IMBALANCE, "15m")

        bars = series.bars
        bar_t = bars[-1]
        ti_val = ti_obs.value if ti_obs is not None else None
        bar_tbq = bar_t.taker_buy_quote_volume
        bar_qv = bar_t.quote_volume
        if ti_val is None and bar_tbq is not None and bar_qv is not None and bar_qv > 0:
            ti_val = float((bar_tbq * 2 - bar_qv) / bar_qv)
        if atr_pair is None or oi_pair is None or ti_val is None:
            return NoTrade(
                strategy_id=self.strategy_id,
                code="OI_TAKER_UNAVAILABLE",
                detail_vi="Thiếu OI growth (contract units), Taker Imbalance hoặc ATR 15m.",
            )

        atr_obs, atr_val = atr_pair
        oi_obs, oi_g = oi_pair
        prev = bars[-1 - self.breakout_lookback : -1]
        hh24 = max(float(b.high) for b in prev)
        ll24 = min(float(b.low) for b in prev)
        close_t = float(bar_t.close)

        if oi_g > self.min_oi_growth and ti_val > self.min_taker_imbalance and close_t > hh24:
            direction = "long"
        elif oi_g > self.min_oi_growth and ti_val < -self.min_taker_imbalance and close_t < ll24:
            direction = "short"
        else:
            return NoTrade(
                strategy_id=self.strategy_id,
                code="NO_SIGNAL",
                detail_vi=(
                    f"Chưa đạt phá vỡ 24 nến kèm OI growth và Taker Imbalance "
                    f"(oi_growth={oi_g:+.4f}, TI={ti_val:+.2f})."
                ),
            )

        ev_feats = (atr_obs, oi_obs, ti_obs) if ti_obs is not None else (atr_obs, oi_obs)
        return _build_candidate(
            rule=self,
            strategy_id=self.strategy_id,
            release_id=self.release_id,
            recipe=self.recipe,
            snapshot=snapshot,
            settings=settings,
            entry_bar=bar_t,
            direction=direction,
            atr_value=atr_val,
            valid_duration=timedelta(minutes=15),
            evidence_features=ev_feats,
            evidence_bars=(bar_t,),
            reason_code="H12_OI_TAKER_BREAKOUT",
            detail_vi=(
                f"H12 OI + Taker Breakout {direction.upper()}: "
                f"oi_growth={oi_g:+.4f}, TI={ti_val:+.2f}."
            ),
        )


@dataclass(frozen=True, slots=True)
class H13CvdDivergenceExhaustionRule:
    """H13 — Phân kỳ CVD trong phiên UTC (reset 00:00 UTC) xác nhận cạn lực tại biên 20 nến 5m."""

    strategy_id: str = "H13"
    release_id: str = "h13-v1"
    recipe: ExitRecipe = ExitRecipe(
        recipe_id="h13-exit-v1",
        stop_atr_multiple=1.5,
        take_profit_atr_multiple=2.0,
        max_hold_bars=12,
    )
    sweep_lookback: int = 20

    @property
    def content_hash(self) -> str:
        return release_content_hash(self)

    def evaluate(
        self, snapshot: DecisionSnapshot, settings: StrategySelection
    ) -> StrategyCandidate | NoTrade:
        series, err = _precheck(
            self.strategy_id,
            self.release_id,
            snapshot,
            settings,
            entry_timeframe="5m",
            min_bars=self.sweep_lookback + 1,
        )
        if err is not None:
            return err
        assert series is not None

        atr_pair = _ready_float(snapshot, "atr_14", "5m")
        cvd_obs = _ready_feature(snapshot, FEATURE_H13_CVD_SESSION, "5m")
        cvd_lag_obs = _ready_feature(snapshot, FEATURE_H13_CVD_LAG20, "5m")
        count_obs = _ready_feature(snapshot, FEATURE_H13_SESSION_BAR_COUNT, "5m")
        if cvd_obs is None or cvd_lag_obs is None or count_obs is None:
            derived = compute_h13_cvd_features(
                series.bars,
                as_of=snapshot.decision_time,
                session_min_bars=self.sweep_lookback,
                timeframe="5m",
            )
            by_name = {item.name: item for item in derived if item.quality is FeatureQuality.READY}
            cvd_obs = cvd_obs or by_name.get(FEATURE_H13_CVD_SESSION)
            cvd_lag_obs = cvd_lag_obs or by_name.get(FEATURE_H13_CVD_LAG20)
            count_obs = count_obs or by_name.get(FEATURE_H13_SESSION_BAR_COUNT)

        cvd_val = cvd_obs.value if cvd_obs is not None else None
        cvd_lag_val = cvd_lag_obs.value if cvd_lag_obs is not None else None
        count_val = count_obs.value if count_obs is not None else None
        if (
            atr_pair is None
            or cvd_obs is None
            or cvd_lag_obs is None
            or count_obs is None
            or cvd_val is None
            or cvd_lag_val is None
            or count_val is None
            or count_val < float(self.sweep_lookback)
        ):
            return NoTrade(
                strategy_id=self.strategy_id,
                code="CVD_SESSION_UNAVAILABLE",
                detail_vi=(
                    "Thiếu chuỗi CVD phiên UTC (cần tối thiểu 20 nến 5m có taker flow) hoặc ATR."
                ),
            )

        atr_obs, atr_val = atr_pair
        bars = series.bars
        bar_t = bars[-1]
        prev = bars[-1 - self.sweep_lookback : -1]
        hh20 = max(float(b.high) for b in prev)
        ll20 = min(float(b.low) for b in prev)
        high_t = float(bar_t.high)
        low_t = float(bar_t.low)
        close_t = float(bar_t.close)

        if high_t > hh20 and close_t < hh20 and cvd_val < cvd_lag_val:
            direction = "short"
        elif low_t < ll20 and close_t > ll20 and cvd_val > cvd_lag_val:
            direction = "long"
        else:
            return NoTrade(
                strategy_id=self.strategy_id,
                code="NO_SIGNAL",
                detail_vi="Chưa có mẫu hình quét biên 20 nến kèm phân kỳ CVD cạn lực.",
            )

        return _build_candidate(
            rule=self,
            strategy_id=self.strategy_id,
            release_id=self.release_id,
            recipe=self.recipe,
            snapshot=snapshot,
            settings=settings,
            entry_bar=bar_t,
            direction=direction,
            atr_value=atr_val,
            valid_duration=timedelta(minutes=5),
            evidence_features=(atr_obs, cvd_obs, cvd_lag_obs, count_obs),
            evidence_bars=(bar_t,),
            reason_code="H13_CVD_EXHAUSTION_DIVERGENCE",
            detail_vi=(
                f"H13 CVD Divergence {direction.upper()}: quét biên {self.sweep_lookback} nến 5m "
                f"với CVD={cvd_val:.2f} vs CVD[t-20]={cvd_lag_val:.2f}."
            ),
        )


@dataclass(frozen=True, slots=True)
class H14OrderBookImbalanceRule:
    """H14 — Microstructure mất cân bằng sổ lệnh L2 (`IB`) + dòng lệnh 3 giây (`TF`)."""

    strategy_id: str = "H14"
    release_id: str = "h14-v1"
    recipe: ExitRecipe = ExitRecipe(
        recipe_id="h14-exit-v1",
        stop_atr_multiple=1.0,
        take_profit_atr_multiple=1.6,
        max_hold_bars=1,
    )
    min_imbalance: float = 0.6
    min_signed_flow: float = 0.3
    max_spread_bps: float = 2.0
    max_book_age_ms: float = 250.0
    min_sustained_seconds: float = 1.0

    @property
    def content_hash(self) -> str:
        return release_content_hash(self)

    def evaluate(
        self, snapshot: DecisionSnapshot, settings: StrategySelection
    ) -> StrategyCandidate | NoTrade:
        series, err = _precheck(
            self.strategy_id,
            self.release_id,
            snapshot,
            settings,
            entry_timeframe="1m",
            min_bars=1,
        )
        if err is not None:
            return err
        assert series is not None

        atr_pair = _ready_float(snapshot, "atr_14", "1m")
        ib_pair = _ready_float(snapshot, FEATURE_L2_IMBALANCE_5, "1m")
        tf_pair = _ready_float(snapshot, FEATURE_L2_SIGNED_FLOW_3S, "1m")
        spread_pair = _ready_float(snapshot, FEATURE_L2_SPREAD_BPS, "1m")
        age_pair = _ready_float(snapshot, FEATURE_L2_BOOK_AGE_MS, "1m")
        sust_pair = _ready_float(snapshot, FEATURE_L2_SUSTAINED_SECONDS, "1m")
        if (
            atr_pair is None
            or ib_pair is None
            or tf_pair is None
            or spread_pair is None
            or age_pair is None
            or sust_pair is None
        ):
            return NoTrade(
                strategy_id=self.strategy_id,
                code="L2_MICROSTRUCTURE_UNAVAILABLE",
                detail_vi="Thiếu sổ lệnh L2 đồng bộ (`depthUpdate`), signed flow 3s hoặc ATR 1m.",
            )

        atr_obs, atr_val = atr_pair
        ib_obs, ib = ib_pair
        tf_obs, tf = tf_pair
        spread_obs, spread_val = spread_pair
        age_obs, age_val = age_pair
        sust_obs, sust_val = sust_pair
        if (
            spread_val > self.max_spread_bps
            or age_val > self.max_book_age_ms
            or sust_val < self.min_sustained_seconds
        ):
            return NoTrade(
                strategy_id=self.strategy_id,
                code="L2_QUALITY_GATE_BLOCKED",
                detail_vi=(
                    f"Cổng chất lượng L2 chặn (spread={spread_val:.2f}bps, "
                    f"age={age_val:.0f}ms, sustained={sust_val:.2f}s)."
                ),
            )

        if ib > self.min_imbalance and tf > self.min_signed_flow:
            direction = "long"
        elif ib < -self.min_imbalance and tf < -self.min_signed_flow:
            direction = "short"
        else:
            return NoTrade(
                strategy_id=self.strategy_id,
                code="NO_SIGNAL",
                detail_vi=f"IB ({ib:+.2f}) và TF 3s ({tf:+.2f}) chưa vượt ngưỡng microstructure.",
            )

        bar_t = series.bars[-1]
        return _build_candidate(
            rule=self,
            strategy_id=self.strategy_id,
            release_id=self.release_id,
            recipe=self.recipe,
            snapshot=snapshot,
            settings=settings,
            entry_bar=bar_t,
            direction=direction,
            atr_value=atr_val,
            valid_duration=timedelta(seconds=30),
            evidence_features=(atr_obs, ib_obs, tf_obs, spread_obs, age_obs, sust_obs),
            evidence_bars=(bar_t,),
            reason_code="H14_L2_BOOK_IMBALANCE_FLOW",
            detail_vi=(
                f"H14 L2 Imbalance {direction.upper()}: IB={ib:+.2f}, TF3s={tf:+.2f}, "
                f"spread={spread_val:.2f}bps."
            ),
        )


MICROSTRUCTURE_RULES: tuple[tuple[object, str, str, str], ...] = (
    (
        H10FundingCrowdingReversalRule(),
        "Đảo chiều quá tải funding cực trị (1h)",
        (
            "Funding z-score 30d chuẩn hóa theo giờ (>|2,0|) + OI Δln z-score (>1,0) "
            "+ phá biên 12 nến 1h."
        ),
        "h10-exit-v1",
    ),
    (
        H12OiTakerBreakoutRule(),
        "Phá vỡ xác nhận tăng trưởng OI và Taker Flow (15m)",
        (
            "Đóng cửa vượt HH24/LL24 nến 15m kèm OI growth > 0,02 (contract units) "
            "và Taker Imbalance > |0,15|."
        ),
        "h12-exit-v1",
    ),
    (
        H13CvdDivergenceExhaustionRule(),
        "Phân kỳ CVD cạn lực trong phiên UTC (5m)",
        "Quét biên 20 nến 5m nhưng đóng quay lại bên trong và phân kỳ CVD phiên (reset 00:00 UTC).",
        "h13-exit-v1",
    ),
    (
        H14OrderBookImbalanceRule(),
        "Mất cân bằng sổ lệnh L2 và dòng lệnh 3 giây (1m)",
        (
            "Đồng bộ L2 diff-depth (`pu`) với IB > |0,60|, signed flow 3s > |0,30|, "
            "spread ≤ 2bps, age ≤ 250ms."
        ),
        "h14-exit-v1",
    ),
)

__all__ = [
    "H10FundingCrowdingReversalRule",
    "H12OiTakerBreakoutRule",
    "H13CvdDivergenceExhaustionRule",
    "H14OrderBookImbalanceRule",
    "MICROSTRUCTURE_RULES",
]
