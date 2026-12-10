"""Kiểm thử đơn vị CRY-246 (WP-02E/RL9): cancel/expire, UNKNOWN reconcile & reduce-only."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from tests.unit.test_paper_execution import NOW, _bar, _plan

from trading_bot.application.paper_lifecycle import (
    PaperLifecycleConflict,
    PaperLifecycleCoordinator,
)
from trading_bot.domain.execution.paper import (
    OrderStatus,
    PaperExecutionGateway,
    PaperExecutionPolicy,
)
from trading_bot.domain.execution.paper_state import PaperExecutionSnapshot

ACCOUNT_ID = UUID("11111111-1111-1111-1111-111111111111")


@dataclass
class _Checkpoint:
    revision: int
    event_key: str
    event_hash: str
    event_scope: str | None
    event_at: datetime
    snapshot: PaperExecutionSnapshot


class _MemoryCheckpoints:
    def __init__(self, snapshot: PaperExecutionSnapshot) -> None:
        self.rows = [_Checkpoint(1, "seed", "0" * 64, None, NOW, snapshot)]

    async def lock_account(self, _uow: object, *, account_id: UUID) -> None:
        assert account_id == ACCOUNT_ID

    async def load_latest(
        self, _uow: object, *, account_id: UUID
    ) -> tuple[int, PaperExecutionSnapshot]:
        del account_id
        latest = self.rows[-1]
        return latest.revision, latest.snapshot

    async def verify_ledger_consistency(
        self, _uow: object, *, account_id: UUID, snapshot: PaperExecutionSnapshot
    ) -> None:
        assert account_id == ACCOUNT_ID
        assert snapshot is not None

    async def append(
        self,
        _uow: object,
        *,
        account_id: UUID,
        event_key: str,
        event_hash: str,
        snapshot: PaperExecutionSnapshot,
        occurred_at: datetime,
        event_scope: str | None = None,
        fencing_token: object = None,
    ) -> SimpleNamespace:
        del account_id, fencing_token
        for row in self.rows:
            if row.event_key == event_key:
                return SimpleNamespace(
                    revision=self.rows[-1].revision,
                    snapshot=self.rows[-1].snapshot,
                    duplicate=True,
                )
        row = _Checkpoint(
            self.rows[-1].revision + 1,
            event_key,
            event_hash,
            event_scope,
            occurred_at,
            snapshot,
        )
        self.rows.append(row)
        return SimpleNamespace(revision=row.revision, snapshot=snapshot, duplicate=False)


class _CallbackUow:
    def __init__(self) -> None:
        self.callbacks: list[object] = []

    def after_commit(self, callback: object) -> None:
        self.callbacks.append(callback)

    def commit_callbacks(self) -> None:
        for callback in self.callbacks:
            if callable(callback):
                callback()
        self.callbacks.clear()


class _MemoryLedger:
    def __init__(self, intent_uuid: UUID, trade_uuid: UUID) -> None:
        self.intent_uuid = intent_uuid
        self.trade_uuid = trade_uuid
        self.transitions: list[str] = []
        self.cancelled: int = 0
        self.released: int = 0
        self.marked_unknown: int = 0
        self.exit_fills: list[dict[str, object]] = []
        self.closed_trades: list[UUID] = []

    async def find_intent_id(
        self, _uow: object, *, account_id: UUID, idempotency_key: str
    ) -> UUID | None:
        del account_id, idempotency_key
        return self.intent_uuid

    async def find_open_trade_id(self, _uow: object, *, intent_id: UUID) -> UUID | None:
        del intent_id
        return self.trade_uuid

    async def record_order_transition(
        self, _uow: object, *, intent_id: UUID, status: str, occurred_at: datetime
    ) -> bool:
        del intent_id, occurred_at
        self.transitions.append(status)
        return True

    async def cancel_remainder(
        self, _uow: object, *, intent_id: UUID, occurred_at: datetime
    ) -> bool:
        del intent_id, occurred_at
        self.cancelled += 1
        return True

    async def release_reservation_for_terminal_no_fill(
        self, _uow: object, *, intent_id: UUID
    ) -> None:
        del intent_id
        self.released += 1

    async def mark_reservation_unknown(self, _uow: object, *, intent_id: UUID) -> None:
        del intent_id
        self.marked_unknown += 1

    async def append_exit_fill(
        self,
        _uow: object,
        *,
        intent_id: UUID,
        fill_key: str,
        bar_key: str,
        fill_policy_version: str,
        quantity: Decimal,
        price: Decimal,
        fee_amount: Decimal,
        slippage_amount: Decimal,
        occurred_at: datetime,
        exit_reason: str,
    ) -> bool:
        del intent_id, bar_key, fill_policy_version, price, fee_amount, slippage_amount, occurred_at
        if any(row["fill_key"] == fill_key for row in self.exit_fills):
            return False
        self.exit_fills.append(
            {"fill_key": fill_key, "quantity": quantity, "exit_reason": exit_reason}
        )
        return True

    async def close_trade(
        self, _uow: object, *, trade_id: UUID, gross_pnl: Decimal, closed_at: datetime
    ) -> None:
        del gross_pnl, closed_at
        self.closed_trades.append(trade_id)


def _policy() -> PaperExecutionPolicy:
    return PaperExecutionPolicy(
        version_id="paper-fill-v1",
        latency=timedelta(0),
        spread_rate=Decimal("0.001"),
        slippage_rate=Decimal("0.002"),
        fee_rate=Decimal("0.001"),
    )


def _setup_open_order() -> tuple[
    PaperExecutionGateway, _MemoryLedger, _MemoryCheckpoints, PaperLifecycleCoordinator, str
]:
    gateway = PaperExecutionGateway(_policy())
    order = gateway.submit(_plan(), "idem-entry-1", submitted_at=NOW)
    ledger = _MemoryLedger(uuid4(), uuid4())
    checkpoints = _MemoryCheckpoints(gateway.export_state())
    coordinator = PaperLifecycleCoordinator(gateway, ledger, checkpoints=checkpoints)  # type: ignore[arg-type]
    return gateway, ledger, checkpoints, coordinator, order.intent_id


@pytest.mark.asyncio
async def test_cancel_and_expire_entry_durable_and_idempotent() -> None:
    """Hủy/hết hạn entry bền vững: giải phóng reservation 1 lần, retry không lặp lại."""
    gateway, ledger, checkpoints, coordinator, intent_id = _setup_open_order()
    uow = _CallbackUow()

    res = await coordinator.cancel_or_expire_entry(
        uow,  # type: ignore[arg-type]
        account_id=ACCOUNT_ID,
        paper_intent_id=intent_id,
        target_status=OrderStatus.EXPIRED,
        reason="Hết thời gian chờ lệnh LIMIT",
        occurred_at=NOW + timedelta(minutes=5),
    )
    assert res.transitioned is True
    assert res.reservation_released is True
    assert res.order.status is OrderStatus.EXPIRED
    # Gateway chưa đổi trước commit.
    assert gateway.order(intent_id).status is OrderStatus.ACCEPTED
    uow.commit_callbacks()
    assert gateway.order(intent_id).status is OrderStatus.EXPIRED
    assert ledger.transitions == ["EXPIRED"]
    assert ledger.released == 1
    assert len(checkpoints.rows) == 2

    # Retry idempotent không giải phóng reservation lần 2.
    uow2 = _CallbackUow()
    retry = await coordinator.cancel_or_expire_entry(
        uow2,  # type: ignore[arg-type]
        account_id=ACCOUNT_ID,
        paper_intent_id=intent_id,
        target_status=OrderStatus.EXPIRED,
        reason="Hết thời gian chờ lệnh LIMIT",
        occurred_at=NOW + timedelta(minutes=6),
    )
    assert retry.transitioned is False
    assert retry.reservation_released is False
    assert ledger.released == 1


@pytest.mark.asyncio
async def test_unknown_cannot_cancel_without_evidence_and_reconciles_with_evidence() -> None:
    """UNKNOWN bị chặn hủy trực tiếp; chỉ giải phóng khi reconcile có evidence_id & order_absent."""
    gateway, ledger, checkpoints, coordinator, intent_id = _setup_open_order()
    uow = _CallbackUow()

    unk = await coordinator.mark_order_unknown(
        uow,  # type: ignore[arg-type]
        account_id=ACCOUNT_ID,
        paper_intent_id=intent_id,
        reason="Mất kết nối giữa chừng",
        occurred_at=NOW + timedelta(minutes=1),
    )
    assert unk.transitioned is True
    uow.commit_callbacks()
    assert gateway.order(intent_id).status is OrderStatus.UNKNOWN
    assert ledger.marked_unknown == 1

    # Cố hủy trực tiếp UNKNOWN -> fail-closed.
    with pytest.raises(PaperLifecycleConflict):
        await coordinator.cancel_or_expire_entry(
            _CallbackUow(),  # type: ignore[arg-type]
            account_id=ACCOUNT_ID,
            paper_intent_id=intent_id,
            target_status=OrderStatus.CANCELLED,
            reason="Thử hủy bỏ qua reconcile",
            occurred_at=NOW + timedelta(minutes=2),
        )

    # Reconcile thiếu evidence_id -> fail-closed.
    with pytest.raises(PaperLifecycleConflict):
        await coordinator.reconcile_unknown_order(
            _CallbackUow(),  # type: ignore[arg-type]
            account_id=ACCOUNT_ID,
            paper_intent_id=intent_id,
            order_absent=True,
            evidence_id=" ",
            reason="Thiếu bằng chứng",
            occurred_at=NOW + timedelta(minutes=2),
        )

    # Reconcile khi order_absent=False -> giữ nguyên UNKNOWN.
    kept = await coordinator.reconcile_unknown_order(
        _CallbackUow(),  # type: ignore[arg-type]
        account_id=ACCOUNT_ID,
        paper_intent_id=intent_id,
        order_absent=False,
        evidence_id="snapshot-1",
        reason="Chưa xác nhận vắng mặt",
        occurred_at=NOW + timedelta(minutes=2),
    )
    assert kept.resolved is False
    assert ledger.released == 0

    # Reconcile có chứng cứ order_absent=True -> chuyển CANCELLED & giải phóng reservation.
    uow_rec = _CallbackUow()
    resolved = await coordinator.reconcile_unknown_order(
        uow_rec,  # type: ignore[arg-type]
        account_id=ACCOUNT_ID,
        paper_intent_id=intent_id,
        order_absent=True,
        evidence_id="venue-snap-99",
        reason="Xác nhận order không tồn tại",
        occurred_at=NOW + timedelta(minutes=3),
    )
    assert resolved.resolved is True
    assert resolved.reservation_released is True
    uow_rec.commit_callbacks()
    assert gateway.order(intent_id).status is OrderStatus.CANCELLED
    assert ledger.cancelled == 1
    assert ledger.released == 1
    assert len(checkpoints.rows) == 3


@pytest.mark.asyncio
async def test_independent_reduce_only_partial_then_full_and_idempotent() -> None:
    """Lệnh reduce-only độc lập giảm một phần rồi đóng hết vị thế + ledger + checkpoint."""
    gateway = PaperExecutionGateway(_policy())
    order = gateway.submit(_plan(), "idem-entry-open", submitted_at=NOW)
    gateway.apply_market_event(_bar("BTCUSDT:1m:open", 1))
    pos = gateway.position(order.intent_id)
    assert pos is not None
    open_qty = pos.quantity

    ledger = _MemoryLedger(uuid4(), uuid4())
    checkpoints = _MemoryCheckpoints(gateway.export_state())
    coordinator = PaperLifecycleCoordinator(gateway, ledger, checkpoints=checkpoints)  # type: ignore[arg-type]

    # Chặn khối lượng vượt quá vị thế đang mở.
    with pytest.raises(PaperLifecycleConflict):
        await coordinator.submit_independent_reduce_only(
            _CallbackUow(),  # type: ignore[arg-type]
            account_id=ACCOUNT_ID,
            position_id=order.intent_id,
            quantity=open_qty + Decimal("0.1"),
            reference_price=Decimal("102"),
            idempotency_key="ro-oversize",
            reason="Giảm vượt vị thế",
            occurred_at=NOW + timedelta(minutes=20),
        )

    half_qty = open_qty / Decimal("2")
    uow1 = _CallbackUow()
    r1 = await coordinator.submit_independent_reduce_only(
        uow1,  # type: ignore[arg-type]
        account_id=ACCOUNT_ID,
        position_id=order.intent_id,
        quantity=half_qty,
        reference_price=Decimal("102"),
        idempotency_key="ro-part-1",
        reason="Chốt lời chủ động 50%",
        occurred_at=NOW + timedelta(minutes=20),
    )
    assert r1.closed is False
    assert r1.trade_closed is False
    assert r1.remaining_quantity == open_qty - half_qty
    uow1.commit_callbacks()
    assert len(ledger.exit_fills) == 1
    assert ledger.closed_trades == []

    # Đóng phần còn lại -> đóng trade luôn.
    uow2 = _CallbackUow()
    r2 = await coordinator.submit_independent_reduce_only(
        uow2,  # type: ignore[arg-type]
        account_id=ACCOUNT_ID,
        position_id=order.intent_id,
        quantity=open_qty - half_qty,
        reference_price=Decimal("103"),
        idempotency_key="ro-part-2",
        reason="Đóng nốt phần còn lại",
        occurred_at=NOW + timedelta(minutes=25),
    )
    assert r2.closed is True
    assert r2.trade_closed is True
    uow2.commit_callbacks()
    assert len(ledger.exit_fills) == 2
    assert ledger.closed_trades == [ledger.trade_uuid]

    # Retry trên vị thế đã đóng -> idempotent, không ghi thêm exit fill.
    r_retry = await coordinator.submit_independent_reduce_only(
        _CallbackUow(),  # type: ignore[arg-type]
        account_id=ACCOUNT_ID,
        position_id=order.intent_id,
        quantity=open_qty - half_qty,
        reference_price=Decimal("103"),
        idempotency_key="ro-part-2",
        reason="Retry đóng vị thế",
        occurred_at=NOW + timedelta(minutes=26),
    )
    assert r_retry.closed is True
    assert r_retry.trade_closed is False
    assert len(ledger.exit_fills) == 2
