"""TDD unit tests cho Diff-depth L2 stream (/public) và đồng bộ LocalOrderBook (WP-07B/H14)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from trading_bot.adapters.binance_usdm.market_data import MarketDataContractError
from trading_bot.adapters.binance_usdm.market_stream import (
    BinanceUsdMEventStream,
    build_event_stream_names,
    parse_market_event_message,
)
from trading_bot.domain.market.diff_depth_book import DiffDepthBookStatus, LocalOrderBook
from trading_bot.domain.market.stream_events import DiffDepthEvent
from trading_bot.domain.strategy.contracts import FeatureQuality
from trading_bot.ports.market_data import OrderBookSnapshot as PortOrderBookSnapshot

T0 = datetime(2026, 11, 30, 10, 0, 0, tzinfo=UTC)


def _depth_msg(
    *,
    stream: str = "btcusdt@depth@100ms",
    symbol: str = "BTCUSDT",
    first_u: int = 100,
    final_u: int = 105,
    prev_u: int = 99,
    bids: list[list[str]] | None = None,
    asks: list[list[str]] | None = None,
    event_ms: int | None = None,
    tx_ms: int | None = None,
) -> str:
    ev_ms = event_ms if event_ms is not None else int(T0.timestamp() * 1000)
    t_ms = tx_ms if tx_ms is not None else ev_ms - 5
    return json.dumps(
        {
            "stream": stream,
            "data": {
                "e": "depthUpdate",
                "E": ev_ms,
                "T": t_ms,
                "s": symbol,
                "U": first_u,
                "u": final_u,
                "pu": prev_u,
                "b": bids if bids is not None else [["90000.0", "2.5"], ["89999.0", "1.0"]],
                "a": asks if asks is not None else [["90001.0", "1.5"], ["90002.0", "0.5"]],
            },
        }
    )


def _snapshot(
    *,
    last_update_id: int = 102,
    bids: tuple[tuple[Decimal, Decimal], ...] = (
        (Decimal("90000"), Decimal("1.0")),
        (Decimal("89998"), Decimal("2.0")),
    ),
    asks: tuple[tuple[Decimal, Decimal], ...] = (
        (Decimal("90001"), Decimal("1.0")),
        (Decimal("90003"), Decimal("2.0")),
    ),
    observed_at: datetime = T0,
) -> PortOrderBookSnapshot:
    return PortOrderBookSnapshot(
        symbol="BTCUSDT",
        last_update_id=last_update_id,
        bids=bids,
        asks=asks,
        observed_at=observed_at,
        received_at=observed_at,
        available_at=observed_at,
    )


def test_diff_depth_stream_name_uses_public_route_and_keeps_depth_rejected() -> None:
    import httpx2

    assert build_event_stream_names(("BTCUSDT",), ("diff_depth",)) == ("btcusdt@depth@100ms",)
    stream = BinanceUsdMEventStream(
        symbols=("BTCUSDT",),
        kinds=("diff_depth",),
        client=httpx2.AsyncClient(),
    )
    assert stream.url == "wss://fstream.binance.com/public/stream?streams=btcusdt@depth@100ms"

    with pytest.raises(ValueError, match="route"):
        BinanceUsdMEventStream(
            symbols=("BTCUSDT",),
            kinds=("diff_depth", "mark_price"),
            client=httpx2.AsyncClient(),
        )
    with pytest.raises(ValueError, match="kinds"):
        build_event_stream_names(("BTCUSDT",), ("depth",))


def test_parse_depth_update_and_reject_invalid_contracts() -> None:
    parsed = parse_market_event_message(_depth_msg(), received_at=T0 + timedelta(milliseconds=10))
    assert isinstance(parsed, DiffDepthEvent)
    assert parsed.symbol == "BTCUSDT"
    assert (parsed.first_update_id, parsed.final_update_id, parsed.prev_final_update_id) == (
        100,
        105,
        99,
    )
    assert parsed.bids == (
        (Decimal("90000.0"), Decimal("2.5")),
        (Decimal("89999.0"), Decimal("1.0")),
    )
    assert parsed.asks == (
        (Decimal("90001.0"), Decimal("1.5")),
        (Decimal("90002.0"), Decimal("0.5")),
    )
    assert len(parsed.checksum) == 64

    # Từ chối U > u, giá không dương, qty âm, sai tên stream
    for bad in (
        _depth_msg(first_u=110, final_u=105),
        _depth_msg(bids=[["0", "1.0"]]),
        _depth_msg(asks=[["90001", "-0.1"]]),
        _depth_msg(stream="ethusdt@depth@100ms", symbol="BTCUSDT"),
    ):
        with pytest.raises(MarketDataContractError):
            parse_market_event_message(bad, received_at=T0 + timedelta(milliseconds=10))


def test_local_order_book_bridges_snapshot_applies_pu_chain_and_deletes_zero_qty() -> None:
    book = LocalOrderBook("BTCUSDT")
    assert book.status is DiffDepthBookStatus.BUFFERING

    # Event cũ hơn snapshot (u < lastUpdateId), event cầu nối (U <= 102 <= u),
    # và event kế tiếp (pu == 105).
    ev_old = parse_market_event_message(
        _depth_msg(first_u=95, final_u=101, prev_u=94, bids=[["89990", "9"]]),
        received_at=T0,
    )
    ev_bridge = parse_market_event_message(
        _depth_msg(
            first_u=102,
            final_u=105,
            prev_u=99,
            bids=[["90000", "4.0"], ["89998", "0"]],
            asks=[["90001", "1.0"]],
            event_ms=int((T0 + timedelta(milliseconds=50)).timestamp() * 1000),
        ),
        received_at=T0 + timedelta(milliseconds=60),
    )
    ev_next = parse_market_event_message(
        _depth_msg(
            first_u=106,
            final_u=108,
            prev_u=105,
            bids=[["89999", "2.0"]],
            asks=[["90002", "1.0"]],
            event_ms=int((T0 + timedelta(milliseconds=100)).timestamp() * 1000),
        ),
        received_at=T0 + timedelta(milliseconds=110),
    )
    assert isinstance(ev_old, DiffDepthEvent)
    assert isinstance(ev_bridge, DiffDepthEvent)
    assert isinstance(ev_next, DiffDepthEvent)

    assert book.buffer_event(ev_old) is True
    assert book.buffer_event(ev_bridge) is True
    assert book.buffer_event(ev_next) is True
    assert book.buffered_count == 3

    assert book.initialize_from_snapshot(_snapshot(last_update_id=102)) is True
    assert book.status is DiffDepthBookStatus.SYNCED
    assert book.last_update_id == 108
    assert book.best_bid() == Decimal("90000")
    assert book.best_ask() == Decimal("90001")
    # 89998 bị xóa vì qty=0 trong bridge; bids còn 90000 (4.0) và 89999 (2.0) => sum bid = 6.0;
    # ask = 1.0 + 1.0 + 2.0 = 4.0 => IB = (6 - 4) / (6 + 4) = 0.2.
    imb = book.top_imbalance(levels=5)
    assert imb == Decimal("0.2")
    snap = book.to_order_book_snapshot(as_of=T0 + timedelta(milliseconds=150))
    assert snap is not None
    assert [lvl.price for lvl in snap.bids] == [Decimal("90000"), Decimal("89999")]

    # Feature L2 cho H14 khớp độ trễ và chất lượng READY
    features = book.to_h14_features(
        as_of=T0 + timedelta(milliseconds=150),
        signed_flow_3s=Decimal("0.45"),
        sustained_seconds=Decimal("1.5"),
    )
    by_name = {f.name: f for f in features}
    assert by_name["l2_imbalance_5"].quality is FeatureQuality.READY
    assert by_name["l2_imbalance_5"].value == pytest.approx(0.2)
    assert by_name["l2_signed_flow_3s"].value == pytest.approx(0.45)
    assert by_name["l2_book_age_ms"].value == pytest.approx(50.0)


def test_local_order_book_fails_closed_on_pu_gap_and_crossed_book() -> None:
    book = LocalOrderBook("BTCUSDT")
    assert book.initialize_from_snapshot(_snapshot(last_update_id=102)) is True

    ev_gap = parse_market_event_message(
        _depth_msg(first_u=110, final_u=112, prev_u=109),
        received_at=T0 + timedelta(milliseconds=20),
    )
    assert isinstance(ev_gap, DiffDepthEvent)
    assert book.apply_event(ev_gap) is False
    assert book.status is DiffDepthBookStatus.DESYNCED
    assert book.resync_count == 1
    assert book.best_bid() is None
    assert book.to_order_book_snapshot(as_of=T0 + timedelta(milliseconds=30)) is None

    features = book.to_h14_features(
        as_of=T0 + timedelta(milliseconds=30),
        signed_flow_3s=Decimal("0.4"),
        sustained_seconds=Decimal("1.0"),
    )
    assert all(f.quality in {FeatureQuality.STALE, FeatureQuality.MISSING} for f in features)

    # Reset và test crossed book -> DESYNCED
    book.reset()
    assert book.status is DiffDepthBookStatus.BUFFERING
    assert book.initialize_from_snapshot(_snapshot(last_update_id=120)) is True
    ev_crossed = parse_market_event_message(
        _depth_msg(first_u=120, final_u=121, prev_u=119, bids=[["90005", "1.0"]]),
        received_at=T0 + timedelta(milliseconds=25),
    )
    assert isinstance(ev_crossed, DiffDepthEvent)
    assert book.apply_event(ev_crossed) is False
    assert book.status is DiffDepthBookStatus.DESYNCED
