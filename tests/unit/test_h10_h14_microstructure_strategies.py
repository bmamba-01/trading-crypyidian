"""TDD unit tests cho hợp đồng feature point-in-time và 4 rule H10, H12, H13, H14."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from trading_bot.application.exit_policy_catalog import build_exit_policy_catalog
from trading_bot.application.learning_feature_vector import _unit_for_feature
from trading_bot.application.strategy_catalog import strategy_registry
from trading_bot.application.strategy_market_requirements import (
    ENTRY_TIMEFRAME_BY_RELEASE,
    FEATURES_BY_RELEASE,
    validate_requirements,
)
from trading_bot.domain.market.diff_depth_book import LocalOrderBook
from trading_bot.domain.market.microstructure_features import (
    FEATURE_H10_FUNDING_ZSCORE,
    FEATURE_H10_OI_DELTA_ZSCORE,
    FEATURE_H12_OI_GROWTH,
    FEATURE_H12_TAKER_IMBALANCE,
    FEATURE_H13_CVD_LAG20,
    FEATURE_H13_CVD_SESSION,
    FEATURE_H13_SESSION_BAR_COUNT,
    compute_h10_funding_oi_features,
    compute_h12_oi_taker_features,
    compute_h13_cvd_features,
    compute_signed_flow_3s,
)
from trading_bot.domain.market.models import OHLCVBar
from trading_bot.domain.market.stream_events import AggTradeEvent
from trading_bot.domain.market.trade_flow import TradeFlowBucket
from trading_bot.domain.strategy.contracts import (
    DecisionSnapshot,
    FeatureObservation,
    FeatureQuality,
    MarketSeries,
    NoTrade,
    SeriesQuality,
    StrategyCandidate,
    StrategySelection,
)
from trading_bot.ports.market_data import (
    FundingRateObservation,
    OpenInterestObservation,
)
from trading_bot.ports.market_data import (
    OrderBookSnapshot as PortOrderBookSnapshot,
)

AS_OF = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


def _selection(release_id: str) -> StrategySelection:
    return StrategySelection(
        published=True,
        settings_version_id="settings-h10-h14",
        active_release_ids=(release_id,),
    )


def _bars(
    *,
    timeframe: str,
    step: timedelta,
    count: int,
    end_at: datetime = AS_OF,
    base_price: Decimal = Decimal("100"),
    high_delta: Decimal = Decimal("2"),
    low_delta: Decimal = Decimal("2"),
    close_step: Decimal = Decimal("0"),
    taker_buy_quote_ratio: Decimal | None = Decimal("0.6"),
    override_last: dict[str, Decimal] | None = None,
) -> tuple[OHLCVBar, ...]:
    items: list[OHLCVBar] = []
    start = end_at - step * count
    for idx in range(count):
        opened = start + step * idx
        closed = opened + step - timedelta(milliseconds=1)
        close_px = base_price + close_step * Decimal(idx)
        open_px = close_px - Decimal("0.2")
        high_px = close_px + high_delta
        low_px = close_px - low_delta
        vol = Decimal("100")
        qvol = close_px * vol
        t_buy_q = qvol * taker_buy_quote_ratio if taker_buy_quote_ratio is not None else None
        if idx == count - 1 and override_last:
            open_px = override_last.get("open", open_px)
            high_px = override_last.get("high", high_px)
            low_px = override_last.get("low", low_px)
            close_px = override_last.get("close", close_px)
            if "taker_buy_quote" in override_last:
                t_buy_q = override_last["taker_buy_quote"]
                qvol = override_last.get("quote_volume", qvol)
        items.append(
            OHLCVBar(
                symbol="BTCUSDT",
                timeframe=timeframe,
                open_time=opened,
                close_time=closed,
                event_at=closed,
                received_at=closed,
                available_at=closed,
                open=open_px,
                high=high_px,
                low=low_px,
                close=close_px,
                volume=vol,
                quote_volume=qvol,
                is_closed=True,
                taker_buy_quote_volume=t_buy_q,
            )
        )
    return tuple(items)


def _snapshot(
    *,
    timeframe: str,
    bars: tuple[OHLCVBar, ...],
    features: tuple[FeatureObservation, ...],
    decision_time: datetime = AS_OF,
) -> DecisionSnapshot:
    atr_obs = FeatureObservation(
        feature_id=f"atr:{timeframe}",
        name="atr_14",
        timeframe=timeframe,
        value=2.0,
        previous_value=1.9,
        available_at=decision_time,
        quality=FeatureQuality.READY,
    )
    return DecisionSnapshot(
        symbol="BTCUSDT",
        decision_time=decision_time,
        snapshot_id="f" * 64,
        series=(
            MarketSeries(
                timeframe=timeframe,
                bars=bars,
                quality=SeriesQuality.READY,
                backfill_complete=True,
            ),
        ),
        features=(atr_obs, *features),
        position_is_flat=True,
        macro_blackout=False,
    )


def test_h10_funding_oi_features_point_in_time_and_no_lookahead() -> None:
    funding: list[FundingRateObservation] = []
    oi: list[OpenInterestObservation] = []
    # 20 mẫu quá khứ cách nhau 8h + 1 mẫu tương lai (bị loại)
    for i in range(20):
        ts = AS_OF - timedelta(hours=8 * (20 - i))
        rate = Decimal("0.0001") if i < 19 else Decimal("0.0020")
        funding.append(
            FundingRateObservation(
                symbol="BTCUSDT",
                funding_time=ts,
                funding_rate=rate,
                mark_price=Decimal("90000"),
                rate_type="SETTLED",
                received_at=ts,
                available_at=ts,
            )
        )
        qty = Decimal("1000") + Decimal(i) * Decimal("5")
        if i == 19:
            qty = Decimal("1500")
        oi.append(
            OpenInterestObservation(
                symbol="BTCUSDT",
                observed_at=ts,
                quantity=qty,
                value=None,
                received_at=ts,
                available_at=ts,
            )
        )
    # Mẫu tương lai (available_at > AS_OF) phải bị loại
    future_ts = AS_OF + timedelta(hours=1)
    funding.append(
        FundingRateObservation(
            symbol="BTCUSDT",
            funding_time=future_ts,
            funding_rate=Decimal("-0.0500"),
            mark_price=Decimal("90000"),
            rate_type="SETTLED",
            received_at=future_ts,
            available_at=future_ts,
        )
    )

    feats = compute_h10_funding_oi_features(funding, oi, as_of=AS_OF, timeframe="1h")
    by_name = {f.name: f for f in feats}
    assert by_name[FEATURE_H10_FUNDING_ZSCORE].quality is FeatureQuality.READY
    assert by_name[FEATURE_H10_FUNDING_ZSCORE].value is not None
    assert by_name[FEATURE_H10_FUNDING_ZSCORE].value > 2.0
    assert by_name[FEATURE_H10_OI_DELTA_ZSCORE].quality is FeatureQuality.READY
    assert by_name[FEATURE_H10_OI_DELTA_ZSCORE].value is not None
    assert by_name[FEATURE_H10_OI_DELTA_ZSCORE].value > 2.0


def test_h12_oi_taker_features_and_complete_bucket_preference() -> None:
    oi = [
        OpenInterestObservation(
            symbol="BTCUSDT",
            observed_at=AS_OF - timedelta(minutes=15 * (5 - i)),
            quantity=Decimal("1000") if i < 4 else Decimal("1050"),
            value=None,
            received_at=AS_OF - timedelta(minutes=15 * (5 - i)),
            available_at=AS_OF - timedelta(minutes=15 * (5 - i)),
        )
        for i in range(5)
    ]
    bars = _bars(timeframe="15m", step=timedelta(minutes=15), count=5, taker_buy_quote_ratio=None)
    incomplete_bucket = TradeFlowBucket(
        symbol="BTCUSDT",
        bucket_start=AS_OF - timedelta(minutes=1),
        bucket_seconds=60,
        buy_quantity=Decimal("8"),
        sell_quantity=Decimal("2"),
        buy_quote=Decimal("800"),
        sell_quote=Decimal("200"),
        trade_count=5,
        first_aggregate_id=1,
        last_aggregate_id=5,
        is_complete=False,
        closed_at=AS_OF,
    )
    feats_missing = compute_h12_oi_taker_features(
        oi, bars, as_of=AS_OF, trade_flow_bucket=incomplete_bucket
    )
    by_name_m = {f.name: f for f in feats_missing}
    assert by_name_m[FEATURE_H12_OI_GROWTH].quality is FeatureQuality.READY
    assert by_name_m[FEATURE_H12_OI_GROWTH].value == pytest.approx(0.048790164, rel=1e-4)
    assert by_name_m[FEATURE_H12_TAKER_IMBALANCE].quality is FeatureQuality.MISSING

    complete_bucket = TradeFlowBucket(
        symbol="BTCUSDT",
        bucket_start=AS_OF - timedelta(minutes=1),
        bucket_seconds=60,
        buy_quantity=Decimal("7"),
        sell_quantity=Decimal("3"),
        buy_quote=Decimal("700"),
        sell_quote=Decimal("300"),
        trade_count=4,
        first_aggregate_id=1,
        last_aggregate_id=4,
        is_complete=True,
        closed_at=AS_OF,
    )
    feats_ok = compute_h12_oi_taker_features(
        oi, bars, as_of=AS_OF, trade_flow_bucket=complete_bucket
    )
    by_name_ok = {f.name: f for f in feats_ok}
    assert by_name_ok[FEATURE_H12_TAKER_IMBALANCE].quality is FeatureQuality.READY
    assert by_name_ok[FEATURE_H12_TAKER_IMBALANCE].value == pytest.approx(0.4)


def test_h13_cvd_session_reset_utc_and_signed_flow_gap_rejection() -> None:
    midnight = datetime(2026, 11, 30, 0, 0, tzinfo=UTC)
    bars = _bars(
        timeframe="5m",
        step=timedelta(minutes=5),
        count=25,
        end_at=midnight + timedelta(minutes=5 * 25),
        taker_buy_quote_ratio=Decimal("0.6"),
    )
    feats = compute_h13_cvd_features(bars, as_of=midnight + timedelta(minutes=5 * 25))
    by_name = {f.name: f for f in feats}
    assert by_name[FEATURE_H13_SESSION_BAR_COUNT].value == pytest.approx(25.0)
    assert by_name[FEATURE_H13_CVD_SESSION].quality is FeatureQuality.READY
    assert by_name[FEATURE_H13_CVD_LAG20].quality is FeatureQuality.READY
    assert by_name[FEATURE_H13_CVD_SESSION].value > by_name[FEATURE_H13_CVD_LAG20].value

    # Gap aggregate_id phải fail-closed trả None
    t_trades = (
        AggTradeEvent(
            "BTCUSDT",
            10,
            Decimal("100"),
            Decimal("2"),
            1,
            1,
            AS_OF - timedelta(seconds=2),
            False,
            AS_OF,
        ),
        AggTradeEvent(
            "BTCUSDT",
            12,
            Decimal("100"),
            Decimal("1"),
            3,
            3,
            AS_OF - timedelta(seconds=1),
            True,
            AS_OF,
        ),
    )
    assert compute_signed_flow_3s(t_trades, as_of=AS_OF) is None

    contiguous = (
        AggTradeEvent(
            "BTCUSDT",
            10,
            Decimal("100"),
            Decimal("3"),
            1,
            1,
            AS_OF - timedelta(seconds=2),
            False,
            AS_OF,
        ),
        AggTradeEvent(
            "BTCUSDT",
            11,
            Decimal("100"),
            Decimal("1"),
            2,
            2,
            AS_OF - timedelta(seconds=1),
            True,
            AS_OF,
        ),
    )
    assert compute_signed_flow_3s(contiguous, as_of=AS_OF) == Decimal("0.5")


def test_h10_h12_h13_h14_rules_evaluate_long_short_and_fail_closed() -> None:
    registry = strategy_registry()
    for rel_id in ("h10-v1", "h12-v1", "h13-v1", "h14-v1"):
        assert registry.get_release(rel_id).status == "EXPERIMENTAL_UNVALIDATED"
        assert rel_id in FEATURES_BY_RELEASE
        assert rel_id in ENTRY_TIMEFRAME_BY_RELEASE

    # H10 Short khi zf > 2, zo > 1, C_t < LL12(t-1)
    h10 = registry.resolve("h10-v1", _selection("h10-v1"))
    bars_1h = _bars(
        timeframe="1h",
        step=timedelta(hours=1),
        count=15,
        override_last={
            "open": Decimal("99"),
            "high": Decimal("99"),
            "low": Decimal("94"),
            "close": Decimal("95"),
        },
    )
    snap_h10 = _snapshot(
        timeframe="1h",
        bars=bars_1h,
        features=(
            FeatureObservation(
                "f1", FEATURE_H10_FUNDING_ZSCORE, "1h", 2.5, None, AS_OF, FeatureQuality.READY
            ),
            FeatureObservation(
                "f2", FEATURE_H10_OI_DELTA_ZSCORE, "1h", 1.4, None, AS_OF, FeatureQuality.READY
            ),
        ),
    )
    res_h10 = h10.evaluate(snap_h10, _selection("h10-v1"))
    assert isinstance(res_h10, StrategyCandidate)
    assert res_h10.direction == "short"

    # H12 Long khi C_t > HH24(t-1), oi_growth > 0.02, TI > 0.15
    h12 = registry.resolve("h12-v1", _selection("h12-v1"))
    bars_15m = _bars(
        timeframe="15m",
        step=timedelta(minutes=15),
        count=26,
        override_last={
            "open": Decimal("101"),
            "high": Decimal("106"),
            "low": Decimal("100"),
            "close": Decimal("105"),
        },
    )
    snap_h12 = _snapshot(
        timeframe="15m",
        bars=bars_15m,
        features=(
            FeatureObservation(
                "f3", FEATURE_H12_OI_GROWTH, "15m", 0.035, None, AS_OF, FeatureQuality.READY
            ),
            FeatureObservation(
                "f4", FEATURE_H12_TAKER_IMBALANCE, "15m", 0.25, None, AS_OF, FeatureQuality.READY
            ),
        ),
    )
    res_h12 = h12.evaluate(snap_h12, _selection("h12-v1"))
    assert isinstance(res_h12, StrategyCandidate)
    assert res_h12.direction == "long"

    # H13 Short exhaustion: H_t > HH20(t-1), C_t < HH20(t-1), CVD_t < CVD[t-20]
    h13 = registry.resolve("h13-v1", _selection("h13-v1"))
    bars_5m = _bars(
        timeframe="5m",
        step=timedelta(minutes=5),
        count=25,
        high_delta=Decimal("2"),
        override_last={
            "open": Decimal("100"),
            "high": Decimal("104"),
            "low": Decimal("99"),
            "close": Decimal("100.5"),
        },
    )
    snap_h13 = _snapshot(
        timeframe="5m",
        bars=bars_5m,
        features=(
            FeatureObservation(
                "f5", FEATURE_H13_CVD_SESSION, "5m", 100.0, None, AS_OF, FeatureQuality.READY
            ),
            FeatureObservation(
                "f6", FEATURE_H13_CVD_LAG20, "5m", 250.0, None, AS_OF, FeatureQuality.READY
            ),
            FeatureObservation(
                "f7", FEATURE_H13_SESSION_BAR_COUNT, "5m", 25.0, None, AS_OF, FeatureQuality.READY
            ),
        ),
    )
    res_h13 = h13.evaluate(snap_h13, _selection("h13-v1"))
    assert isinstance(res_h13, StrategyCandidate)
    assert res_h13.direction == "short"

    # H14 Long từ LocalOrderBook
    h14 = registry.resolve("h14-v1", _selection("h14-v1"))
    book = LocalOrderBook("BTCUSDT")
    assert (
        book.initialize_from_snapshot(
            PortOrderBookSnapshot(
                symbol="BTCUSDT",
                last_update_id=100,
                bids=((Decimal("10000"), Decimal("8.0")), (Decimal("9999"), Decimal("2.0"))),
                asks=((Decimal("10001"), Decimal("1.0")), (Decimal("10002"), Decimal("1.0"))),
                observed_at=AS_OF - timedelta(milliseconds=50),
                received_at=AS_OF - timedelta(milliseconds=40),
                available_at=AS_OF - timedelta(milliseconds=40),
            )
        )
        is True
    )
    l2_feats = book.to_h14_features(
        as_of=AS_OF,
        signed_flow_3s=Decimal("0.45"),
        sustained_seconds=Decimal("1.2"),
    )
    bars_1m = _bars(timeframe="1m", step=timedelta(minutes=1), count=5)
    snap_h14 = _snapshot(timeframe="1m", bars=bars_1m, features=l2_feats)
    res_h14 = h14.evaluate(snap_h14, _selection("h14-v1"))
    assert isinstance(res_h14, StrategyCandidate)
    assert res_h14.direction == "long"

    # H14 phải fail-closed NoTrade khi book quá tuổi (> 250ms)
    stale_l2_feats = book.to_h14_features(
        as_of=AS_OF + timedelta(milliseconds=500),
        signed_flow_3s=Decimal("0.45"),
        sustained_seconds=Decimal("1.2"),
    )
    snap_h14_stale = _snapshot(
        timeframe="1m",
        bars=_bars(
            timeframe="1m",
            step=timedelta(minutes=1),
            count=5,
            end_at=AS_OF + timedelta(milliseconds=500),
        ),
        features=stale_l2_feats,
        decision_time=AS_OF + timedelta(milliseconds=500),
    )
    res_h14_stale = h14.evaluate(snap_h14_stale, _selection("h14-v1"))
    assert isinstance(res_h14_stale, NoTrade)


def test_registry_exit_catalog_and_feature_units_cover_h10_to_h14() -> None:
    validate_requirements(FEATURES_BY_RELEASE)
    catalog_rows = {row.release_id: row for row in build_exit_policy_catalog()}
    for rel_id in ("h10-v1", "h12-v1", "h13-v1", "h14-v1"):
        assert rel_id in catalog_rows

    for name in (
        FEATURE_H10_FUNDING_ZSCORE,
        FEATURE_H10_OI_DELTA_ZSCORE,
        FEATURE_H12_OI_GROWTH,
        FEATURE_H12_TAKER_IMBALANCE,
        FEATURE_H13_CVD_SESSION,
        FEATURE_H13_CVD_LAG20,
        FEATURE_H13_SESSION_BAR_COUNT,
        "l2_imbalance_5",
        "l2_signed_flow_3s",
        "l2_spread_bps",
        "l2_book_age_ms",
        "l2_sustained_seconds",
        "l2_opposite_depth_5",
    ):
        assert _unit_for_feature(name) is not None, name
