"""Unit test cho CRY-33 [SC-2]: VOL-BREAKOUT-001 v1.1.0 & MEAN-REVERT-002 v1.3.0."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from trading_bot.application.strategy_catalog import _CARD_FORMULAS_VI
from trading_bot.application.strategy_pipeline.demo_cards import build_default_demo_cards
from trading_bot.application.strategy_pipeline.pipeline_engine import StrategyPipelineEngine
from trading_bot.application.strategy_pipeline.zone_builder import ZoneBuilder
from trading_bot.domain.market.models import OHLCVBar
from trading_bot.domain.strategy.contracts import DecisionSnapshot, MarketSeries, SeriesQuality


def _cards_by_id():
    return {card.card_id: card for card in build_default_demo_cards()}


def _make_bars(closes: list[float], *, last_bar: tuple[float, float, float, float] | None = None):
    start = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    bars: list[OHLCVBar] = []
    for idx, close_val in enumerate(closes):
        open_time = start + timedelta(minutes=15 * idx)
        close_time = open_time + timedelta(minutes=15)
        prev = closes[idx - 1] if idx > 0 else close_val
        o, h, lo, c = prev, max(prev, close_val) + 0.5, min(prev, close_val) - 0.5, close_val
        if last_bar is not None and idx == len(closes) - 1:
            o, h, lo, c = last_bar
        bars.append(
            OHLCVBar(
                symbol="BTCUSDT",
                timeframe="15m",
                open_time=open_time,
                close_time=close_time,
                available_at=close_time,
                received_at=close_time,
                event_at=close_time,
                open=Decimal(f"{o:.4f}"),
                high=Decimal(f"{h:.4f}"),
                low=Decimal(f"{lo:.4f}"),
                close=Decimal(f"{c:.4f}"),
                volume=Decimal("100.0"),
                is_closed=True,
                source="qa_synthetic",
            )
        )
    return tuple(bars)


def test_vol_breakout_001_v110_matches_wick_rejection_logic_honestly() -> None:
    card = _cards_by_id()["SC-BINANCE-USDM-VOL-BREAKOUT-001"]
    assert card.version == "1.1.0"
    assert card.name == "Wick Rejection & ATR Volatility"
    assert "donchian" not in card.name.lower()

    trigger = next(n for n in card.nodes if n.node_id == "l5_trigger")
    assert trigger.operation == "threshold_trigger"
    assert trigger.parameters["threshold"] == 0.5
    assert trigger.parameters["direction"] == "LONG"

    param_names = {p.name for p in card.parameters}
    assert "min_wick_ratio" in param_names

    formula_vi = _CARD_FORMULAS_VI["SC-BINANCE-USDM-VOL-BREAKOUT-001"].lower()
    assert "donchian" not in formula_vi
    assert "râu dưới" in formula_vi


def test_zone_builder_supports_mean_tp_and_guards_wrong_side() -> None:
    zb = ZoneBuilder()
    long_mean = zb.build_zones(
        direction="LONG",
        current_price=Decimal("95"),
        atr=Decimal("2"),
        sl_multiplier=Decimal("1.5"),
        rr_ratio=Decimal("2.0"),
        target_mean_price=Decimal("100"),
    )
    assert long_mean.take_profit_price == Decimal("100")
    assert long_mean.stop_loss_price == Decimal("92")

    short_mean = zb.build_zones(
        direction="SHORT",
        current_price=Decimal("105"),
        atr=Decimal("2"),
        sl_multiplier=Decimal("1.5"),
        rr_ratio=Decimal("2.0"),
        target_mean_price=Decimal("100"),
    )
    assert short_mean.take_profit_price == Decimal("100")
    assert short_mean.stop_loss_price == Decimal("108")

    # Nếu giá đã vượt qua mean (target ngược phía), fallback về R:R mặc định để không TP lỗ
    fallback = zb.build_zones(
        direction="LONG",
        current_price=Decimal("102"),
        atr=Decimal("2"),
        sl_multiplier=Decimal("1.5"),
        rr_ratio=Decimal("2.0"),
        target_mean_price=Decimal("100"),
    )
    assert fallback.take_profit_price == Decimal("108")


def test_mean_revert_002_v130_uses_ema50_mirrored_wicks_and_tp_at_mean() -> None:
    card = _cards_by_id()["SC-BINANCE-USDM-MEAN-REVERT-002"]
    assert card.version == "1.3.0"

    ema_node = next(n for n in card.nodes if n.node_id == "l2_ema")
    assert ema_node.parameters["period"] == 50

    l6_node = next(n for n in card.nodes if n.node_id == "l6_revert_zones")
    assert l6_node.parameters.get("tp_target") == "mean"

    engine = StrategyPipelineEngine()

    # Kịch bản LONG: 75 nến dao động quanh 100 (đủ warmup EMA50 + Z20) rồi nến cuối sụt xuống 90
    base_closes = [100.0 + (0.5 if i % 2 == 0 else -0.5) for i in range(75)]
    long_closes = [*base_closes, 90.0]
    long_bars = _make_bars(long_closes, last_bar=(91.0, 91.5, 84.0, 90.0))
    long_snap = DecisionSnapshot(
        symbol="BTCUSDT",
        decision_time=long_bars[-1].close_time,
        snapshot_id="mr-long",
        series=(
            MarketSeries(
                timeframe="15m",
                bars=long_bars,
                quality=SeriesQuality.READY,
                expected_interval=timedelta(minutes=15),
                max_event_age=timedelta(minutes=30),
                backfill_complete=True,
            ),
        ),
        features=(),
        position_is_flat=True,
    )
    long_res = engine.execute(card, long_snap)
    assert long_res.candidate is not None
    assert long_res.zones is not None
    assert long_res.candidate.direction == "LONG"
    # TP hướng về EMA50 (~99.6) thay vì nhân cứng R:R=2.0
    assert Decimal("95") < long_res.zones.take_profit_price < Decimal("101")

    # Kịch bản SHORT (bản gương): 75 nến quanh 100 rồi vọt lên 110 với râu trên dài
    short_closes = [*base_closes, 110.0]
    short_bars = _make_bars(short_closes, last_bar=(109.0, 116.0, 108.5, 110.0))
    short_snap = DecisionSnapshot(
        symbol="BTCUSDT",
        decision_time=short_bars[-1].close_time,
        snapshot_id="mr-short",
        series=(
            MarketSeries(
                timeframe="15m",
                bars=short_bars,
                quality=SeriesQuality.READY,
                expected_interval=timedelta(minutes=15),
                max_event_age=timedelta(minutes=30),
                backfill_complete=True,
            ),
        ),
        features=(),
        position_is_flat=True,
    )
    short_res = engine.execute(card, short_snap)
    assert short_res.candidate is not None
    assert short_res.zones is not None
    assert short_res.candidate.direction == "SHORT"
    assert Decimal("99") < short_res.zones.take_profit_price < Decimal("105")
