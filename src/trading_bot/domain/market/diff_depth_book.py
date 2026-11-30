"""Đồng bộ sổ lệnh L2 cục bộ từ Diff. Book Depth Stream (U/u/pu) và snapshot REST (WP-07B/H14).

Quy tắc đồng bộ theo tài liệu Binance USDⓈ-M Futures (kiểm tra 2026-11-30):
https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams/How-to-manage-a-local-order-book-correctly
1. Đệm mọi `depthUpdate` trong khi chưa nạp snapshot.
2. Nạp snapshot REST (`lastUpdateId`), bỏ các event có `u < lastUpdateId`.
3. Event cầu nối đầu tiên sau snapshot phải thỏa `U <= lastUpdateId <= u`.
4. Mọi event tiếp theo phải thỏa `event.prev_final_update_id == last_update_id` (`pu == prev_u`);
   nếu lệch sequence hoặc book bị crossed (`best_bid >= best_ask`), chuyển fail-closed `DESYNCED`
   và xóa trạng thái book để caller resync snapshot mới.
"""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum

from trading_bot.domain.market.order_book import OrderBookLevel, OrderBookSnapshot
from trading_bot.domain.market.stream_events import DiffDepthEvent
from trading_bot.domain.strategy.contracts import FeatureObservation, FeatureQuality
from trading_bot.ports.market_data import OrderBookSnapshot as PortOrderBookSnapshot

_BPS_FACTOR = Decimal("10000")
_ZERO = Decimal("0")
_TWO = Decimal("2")

FEATURE_L2_IMBALANCE_5 = "l2_imbalance_5"
FEATURE_L2_SIGNED_FLOW_3S = "l2_signed_flow_3s"
FEATURE_L2_SPREAD_BPS = "l2_spread_bps"
FEATURE_L2_BOOK_AGE_MS = "l2_book_age_ms"
FEATURE_L2_SUSTAINED_SECONDS = "l2_sustained_seconds"
FEATURE_L2_OPPOSITE_DEPTH_5 = "l2_opposite_depth_5"


class DiffDepthBookStatus(StrEnum):
    """Trạng thái đồng bộ của sổ lệnh cục bộ L2."""

    BUFFERING = "BUFFERING"
    SYNCED = "SYNCED"
    DESYNCED = "DESYNCED"


class LocalOrderBook:
    """Sổ lệnh L2 cục bộ đồng bộ theo sequence `U/u/pu` (thuần, không I/O)."""

    def __init__(self, symbol: str, *, max_buffer: int = 4096) -> None:
        clean = symbol.strip().upper()
        if not clean:
            raise ValueError("symbol của LocalOrderBook không được rỗng.")
        if max_buffer < 1:
            raise ValueError("max_buffer phải >= 1.")
        self._symbol = clean
        self._max_buffer = max_buffer
        self._status = DiffDepthBookStatus.BUFFERING
        self._bids: dict[Decimal, Decimal] = {}
        self._asks: dict[Decimal, Decimal] = {}
        self._buffer: deque[DiffDepthEvent] = deque()
        self._last_update_id: int | None = None
        self._awaiting_bridge_after_snapshot = False
        self._last_event_at: datetime | None = None
        self._last_received_at: datetime | None = None
        self._resync_count = 0

    @property
    def symbol(self) -> str:
        return self._symbol

    @property
    def status(self) -> DiffDepthBookStatus:
        return self._status

    @property
    def last_update_id(self) -> int | None:
        return self._last_update_id

    @property
    def last_event_at(self) -> datetime | None:
        return self._last_event_at

    @property
    def last_received_at(self) -> datetime | None:
        return self._last_received_at

    @property
    def resync_count(self) -> int:
        return self._resync_count

    @property
    def buffered_count(self) -> int:
        return len(self._buffer)

    def reset(self) -> None:
        """Xóa toàn bộ sổ lệnh/buffer về trạng thái `BUFFERING` để resync từ đầu."""
        self._bids.clear()
        self._asks.clear()
        self._buffer.clear()
        self._last_update_id = None
        self._awaiting_bridge_after_snapshot = False
        self._last_event_at = None
        self._last_received_at = None
        self._status = DiffDepthBookStatus.BUFFERING

    def buffer_event(self, event: DiffDepthEvent) -> bool:
        """Nhận event từ stream: đệm khi BUFFERING, áp dụng ngay khi SYNCED."""
        self._require_symbol(event.symbol)
        if self._status is DiffDepthBookStatus.DESYNCED:
            return False
        if self._status is DiffDepthBookStatus.SYNCED:
            return self.apply_event(event)
        if len(self._buffer) >= self._max_buffer:
            self._fail_desync()
            return False
        self._buffer.append(event)
        return True

    def initialize_from_snapshot(self, snapshot: PortOrderBookSnapshot) -> bool:
        """Khởi tạo từ snapshot REST `/fapi/v1/depth` rồi phát lại buffer qua cầu nối."""
        self._require_symbol(snapshot.symbol)
        if snapshot.last_update_id < 0:
            raise ValueError("last_update_id của snapshot phải không âm.")

        pending = [ev for ev in self._buffer if ev.final_update_id >= snapshot.last_update_id]
        self._buffer.clear()
        self._bids = {price: qty for price, qty in snapshot.bids if qty > _ZERO}
        self._asks = {price: qty for price, qty in snapshot.asks if qty > _ZERO}
        self._last_update_id = snapshot.last_update_id
        self._last_event_at = snapshot.observed_at.astimezone(UTC)
        self._last_received_at = snapshot.received_at.astimezone(UTC)

        if self._is_crossed():
            self._fail_desync()
            return False

        self._status = DiffDepthBookStatus.SYNCED
        self._awaiting_bridge_after_snapshot = True

        if not pending:
            return True

        first = pending[0]
        if not (first.first_update_id <= snapshot.last_update_id <= first.final_update_id):
            self._fail_desync()
            return False

        for ev in pending:
            if not self.apply_event(ev):
                return False
        return True

    def apply_event(self, event: DiffDepthEvent) -> bool:
        """Áp dụng một delta `depthUpdate`; mất chuỗi `pu` hoặc crossed book thì `DESYNCED`."""
        self._require_symbol(event.symbol)
        if self._status is not DiffDepthBookStatus.SYNCED or self._last_update_id is None:
            return False
        if event.final_update_id <= self._last_update_id:
            return True

        if self._awaiting_bridge_after_snapshot:
            valid_bridge = (
                event.first_update_id <= self._last_update_id <= event.final_update_id
                or event.prev_final_update_id == self._last_update_id
            )
            if not valid_bridge:
                self._fail_desync()
                return False
            self._awaiting_bridge_after_snapshot = False
        elif event.prev_final_update_id != self._last_update_id:
            self._fail_desync()
            return False

        for price, qty in event.bids:
            if qty == _ZERO:
                self._bids.pop(price, None)
            else:
                self._bids[price] = qty
        for price, qty in event.asks:
            if qty == _ZERO:
                self._asks.pop(price, None)
            else:
                self._asks[price] = qty

        if self._is_crossed():
            self._fail_desync()
            return False

        self._last_update_id = event.final_update_id
        self._last_event_at = event.event_at.astimezone(UTC)
        self._last_received_at = event.received_at.astimezone(UTC)
        return True

    def best_bid(self) -> Decimal | None:
        if self._status is not DiffDepthBookStatus.SYNCED or not self._bids:
            return None
        return max(self._bids)

    def best_ask(self) -> Decimal | None:
        if self._status is not DiffDepthBookStatus.SYNCED or not self._asks:
            return None
        return min(self._asks)

    def mid_price(self) -> Decimal | None:
        bid = self.best_bid()
        ask = self.best_ask()
        if bid is None or ask is None:
            return None
        return (bid + ask) / _TWO

    def spread_bps(self) -> Decimal | None:
        bid = self.best_bid()
        ask = self.best_ask()
        if bid is None or ask is None:
            return None
        mid = (bid + ask) / _TWO
        if mid <= _ZERO:
            return None
        return (ask - bid) / mid * _BPS_FACTOR

    def top_imbalance(self, levels: int = 5) -> Decimal | None:
        """Tính `(Σbid_qty[1:N] - Σask_qty[1:N]) / (Σbid_qty[1:N] + Σask_qty[1:N])`."""
        if levels < 1:
            raise ValueError("levels phải >= 1.")
        if self._status is not DiffDepthBookStatus.SYNCED:
            return None
        top_bids = sorted(self._bids.items(), key=lambda item: item[0], reverse=True)[:levels]
        top_asks = sorted(self._asks.items(), key=lambda item: item[0])[:levels]
        bid_sum = sum((qty for _, qty in top_bids), _ZERO)
        ask_sum = sum((qty for _, qty in top_asks), _ZERO)
        total = bid_sum + ask_sum
        if total <= _ZERO:
            return None
        return (bid_sum - ask_sum) / total

    def opposite_top_depth(self, direction: str, levels: int = 5) -> Decimal | None:
        """Tổng khối lượng base phía đối ứng (`asks` cho LONG, `bids` cho SHORT)."""
        if levels < 1:
            raise ValueError("levels phải >= 1.")
        if self._status is not DiffDepthBookStatus.SYNCED:
            return None
        clean_dir = direction.strip().upper()
        if clean_dir == "LONG":
            top = sorted(self._asks.items(), key=lambda item: item[0])[:levels]
            return sum((qty for _, qty in top), _ZERO)
        if clean_dir == "SHORT":
            top = sorted(self._bids.items(), key=lambda item: item[0], reverse=True)[:levels]
            return sum((qty for _, qty in top), _ZERO)
        raise ValueError("direction phải là LONG hoặc SHORT.")

    def age_ms(self, as_of: datetime) -> Decimal | None:
        if as_of.tzinfo is None or as_of.utcoffset() is None:
            raise ValueError("as_of phải có múi giờ.")
        if self._status is not DiffDepthBookStatus.SYNCED or self._last_event_at is None:
            return None
        delta_ms = Decimal(
            str((as_of.astimezone(UTC) - self._last_event_at).total_seconds() * 1000.0)
        )
        return delta_ms

    def to_order_book_snapshot(
        self,
        *,
        as_of: datetime,
        depth_limit: int = 50,
        source: str = "BINANCE_USDM_DIFF_DEPTH",
    ) -> OrderBookSnapshot | None:
        """Xuất `OrderBookSnapshot` point-in-time cho cổng L4; fail-closed khi desync/lookahead."""
        if as_of.tzinfo is None or as_of.utcoffset() is None:
            raise ValueError("as_of phải có múi giờ.")
        if depth_limit < 1:
            raise ValueError("depth_limit phải >= 1.")
        if (
            self._status is not DiffDepthBookStatus.SYNCED
            or self._last_event_at is None
            or self._last_received_at is None
        ):
            return None
        cutoff = as_of.astimezone(UTC)
        if self._last_event_at > cutoff or self._last_received_at > cutoff:
            return None
        bids = tuple(
            OrderBookLevel(price=p, quantity=q)
            for p, q in sorted(self._bids.items(), key=lambda item: item[0], reverse=True)[
                :depth_limit
            ]
        )
        asks = tuple(
            OrderBookLevel(price=p, quantity=q)
            for p, q in sorted(self._asks.items(), key=lambda item: item[0])[:depth_limit]
        )
        return OrderBookSnapshot(
            symbol=self._symbol,
            as_of=cutoff,
            event_at=self._last_event_at,
            received_at=self._last_received_at,
            bids=bids,
            asks=asks,
            source=source,
        )

    def to_h14_features(
        self,
        *,
        as_of: datetime,
        signed_flow_3s: Decimal | None,
        sustained_seconds: Decimal,
        max_age_ms: Decimal = Decimal("250"),
        timeframe: str = "1m",
    ) -> tuple[FeatureObservation, ...]:
        """Đóng gói các đặc trưng L2 microstructure phục vụ rule H14 (`FeatureObservation`)."""
        if as_of.tzinfo is None or as_of.utcoffset() is None:
            raise ValueError("as_of phải có múi giờ.")
        cutoff = as_of.astimezone(UTC)
        age = self.age_ms(cutoff)
        synced = (
            self._status is DiffDepthBookStatus.SYNCED
            and self._last_received_at is not None
            and self._last_received_at <= cutoff
            and age is not None
            and Decimal("0") <= age <= max_age_ms
        )
        imb = self.top_imbalance(levels=5) if synced else None
        spread = self.spread_bps() if synced else None
        opp_depth: Decimal | None = None
        if synced and imb is not None:
            opp_depth = self.opposite_top_depth("LONG" if imb >= _ZERO else "SHORT", levels=5)
        avail = min(self._last_received_at or cutoff, cutoff)
        stamp = int(cutoff.timestamp())

        def _obs(name: str, raw: Decimal | None) -> FeatureObservation:
            if not synced:
                quality = FeatureQuality.STALE if raw is not None else FeatureQuality.MISSING
            elif raw is None:
                quality = FeatureQuality.MISSING
            else:
                quality = FeatureQuality.READY
            return FeatureObservation(
                feature_id=f"l2:{self._symbol}:{stamp}:{name}",
                name=name,
                timeframe=timeframe,
                value=float(raw) if raw is not None else None,
                previous_value=None,
                available_at=avail,
                quality=quality,
            )

        return (
            _obs(FEATURE_L2_IMBALANCE_5, imb),
            _obs(FEATURE_L2_SIGNED_FLOW_3S, signed_flow_3s if synced else None),
            _obs(FEATURE_L2_SPREAD_BPS, spread),
            _obs(FEATURE_L2_BOOK_AGE_MS, age if synced else None),
            _obs(FEATURE_L2_SUSTAINED_SECONDS, sustained_seconds if synced else None),
            _obs(FEATURE_L2_OPPOSITE_DEPTH_5, opp_depth),
        )

    def _is_crossed(self) -> bool:
        if not self._bids or not self._asks:
            return False
        return max(self._bids) >= min(self._asks)

    def _fail_desync(self) -> None:
        self._bids.clear()
        self._asks.clear()
        self._buffer.clear()
        self._awaiting_bridge_after_snapshot = False
        self._status = DiffDepthBookStatus.DESYNCED
        self._resync_count += 1

    def _require_symbol(self, symbol: str) -> None:
        if symbol.strip().upper() != self._symbol:
            raise ValueError(f"Symbol {symbol} không khớp LocalOrderBook {self._symbol}.")


__all__ = [
    "DiffDepthBookStatus",
    "FEATURE_L2_BOOK_AGE_MS",
    "FEATURE_L2_IMBALANCE_5",
    "FEATURE_L2_OPPOSITE_DEPTH_5",
    "FEATURE_L2_SIGNED_FLOW_3S",
    "FEATURE_L2_SPREAD_BPS",
    "FEATURE_L2_SUSTAINED_SECONDS",
    "LocalOrderBook",
]
