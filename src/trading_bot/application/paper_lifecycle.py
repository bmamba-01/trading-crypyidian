"""Điều phối vòng đời vị thế PAPER giữa gateway và ledger bền vững."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

from trading_bot.application.paper_recovery import PaperRecoveryConflict
from trading_bot.domain.execution.funding import (
    FUNDING_AMOUNT_QUANTUM,
    FundingSettlement,
    settled_funding_amount,
)
from trading_bot.domain.execution.paper import (
    IntentConflict,
    OrderStatus,
    PaperBar,
    PaperExecutionGateway,
    PaperFill,
    PaperOrderIntent,
    PaperPosition,
)
from trading_bot.domain.execution.paper_state import PaperExecutionSnapshot
from trading_bot.domain.execution.position_monitor import PositionMonitorResult
from trading_bot.domain.execution.runtime_control import FencingToken
from trading_bot.domain.risk.planner import TradePlan

if TYPE_CHECKING:
    from trading_bot.adapters.database.repositories.paper_checkpoints import (
        PaperCheckpointRepository,
    )
    from trading_bot.adapters.database.repositories.paper_ledger import PaperLedgerRepository
    from trading_bot.application.outbox import UnitOfWork


class PaperLifecycleConflict(RuntimeError):
    """Bất nhất giữa trạng thái PAPER trong bộ nhớ và dữ liệu cần ghi ledger."""


@dataclass(frozen=True, slots=True)
class EntryLifecycleResult:
    """Kết quả ghi nhận một market event cho order entry PAPER."""

    order: PaperOrderIntent
    position: PaperPosition | None
    trade_id: UUID | None
    persisted_fill_count: int


@dataclass(frozen=True, slots=True)
class PaperSubmissionResult:
    """Kết quả tạo PAPER intent và checkpoint trong cùng transaction."""

    order: PaperOrderIntent
    ledger_intent_id: UUID
    duplicate: bool


@dataclass(frozen=True, slots=True)
class PositionLifecycleResult:
    """Kết quả monitor vị thế và đồng bộ fill/transition sang ledger."""

    position: PaperPosition
    exit_fill: PaperFill | None
    exit_fill_appended: bool
    trade_closed: bool
    monitor_result: PositionMonitorResult


@dataclass(frozen=True, slots=True)
class EntryControlResult:
    """Kết quả áp pause/resume entry trong một transaction có fence (MB05.6)."""

    entries_paused: bool
    cancelled_intent_ids: tuple[str, ...]
    released_reservation_intent_ids: tuple[UUID, ...]
    checkpoint_revision: int
    gateway: PaperExecutionGateway
    duplicate: bool


@dataclass(frozen=True, slots=True)
class FlattenCloseResult:
    """Một vị thế được đóng từ operation PAPER đã xác nhận."""

    position_id: str
    closed: bool
    fill_key: str | None
    trade_closed: bool


@dataclass(frozen=True, slots=True)
class FundingLifecycleResult:
    """Kết quả ghi một kỳ funding đã chốt cho vị thế PAPER (FX-3 lát 2).

    ``applied`` False nghĩa là kỳ đã ghi từ trước (retry idempotent): không ghi thêm gì.
    """

    position: PaperPosition
    event_id: str
    quantity: Decimal
    amount: Decimal
    applied: bool


@dataclass(frozen=True, slots=True)
class OrderTransitionLifecycleResult:
    """Kết quả chuyển trạng thái CANCELLED/EXPIRED/UNKNOWN bền vững cho order PAPER (RL9)."""

    order: PaperOrderIntent
    ledger_intent_id: UUID
    transitioned: bool
    reservation_released: bool


@dataclass(frozen=True, slots=True)
class UnknownReconcileResult:
    """Kết quả đối soát order UNKNOWN có chứng cứ (RL9)."""

    order: PaperOrderIntent
    ledger_intent_id: UUID
    resolved: bool
    reservation_released: bool


@dataclass(frozen=True, slots=True)
class ReduceOnlyLifecycleResult:
    """Kết quả thực thi lệnh reduce-only độc lập bền vững (RL9)."""

    position_id: str
    reduced_quantity: Decimal
    remaining_quantity: Decimal
    closed: bool
    fill_key: str | None
    trade_closed: bool


# Làm tròn `FUNDING_AMOUNT_QUANTUM` (scale `trade_cost.amount`) trước khi ghi gateway lẫn ledger để
# snapshot và ledger giữ cùng một số (recovery so khớp tuyệt đối `funding_cost` ↔ tổng FUNDING).
__all__ = ["FUNDING_AMOUNT_QUANTUM"]


class PaperLifecycleCoordinator:
    """Nối state machine PAPER với ledger, không tự quản lý transaction."""

    def __init__(
        self,
        gateway: PaperExecutionGateway,
        ledger: PaperLedgerRepository,
        checkpoints: PaperCheckpointRepository | None = None,
    ) -> None:
        self._gateway = gateway
        self._ledger = ledger
        self._checkpoints = checkpoints

    async def hydrate_account(self, uow: UnitOfWork, *, account_id: UUID) -> None:
        """Nạp snapshot account sau khi transaction đọc đã commit thành công."""
        if self._checkpoints is None:
            raise PaperLifecycleConflict("Chưa cấu hình PAPER checkpoint repository.")
        await self._checkpoints.lock_account(uow, account_id=account_id)
        latest = await self._checkpoints.load_latest(uow, account_id=account_id)
        if latest is None:
            raise PaperLifecycleConflict("Không có checkpoint PAPER để hydrate.")
        _, snapshot = latest
        restored = await self._restore_verified(uow, account_id=account_id, snapshot=snapshot)
        uow.after_commit(lambda: self._gateway.replace_state(restored.export_state()))

    async def _restore_verified(
        self, uow: UnitOfWork, *, account_id: UUID, snapshot: PaperExecutionSnapshot
    ) -> PaperExecutionGateway:
        """Kiểm schema/policy và đối soát ledger trước khi tạo candidate gateway."""
        if self._checkpoints is None:
            raise PaperLifecycleConflict("Chưa cấu hình PAPER checkpoint repository.")
        try:
            restored = PaperExecutionGateway.restore(self._gateway.policy, snapshot)
        except IntentConflict as error:
            raise PaperLifecycleConflict("Checkpoint PAPER sai policy hoặc schema.") from error
        try:
            await self._checkpoints.verify_ledger_consistency(
                uow, account_id=account_id, snapshot=snapshot
            )
        except PaperRecoveryConflict as error:
            raise PaperLifecycleConflict(
                "Checkpoint PAPER không khớp ledger; giữ account ở trạng thái fail-closed."
            ) from error
        return restored

    async def apply_entry_pause(
        self,
        uow: UnitOfWork,
        *,
        account_id: UUID,
        event_key: str,
        occurred_at: datetime,
        fencing_token: FencingToken,
        release_reservation: Callable[[UUID], Awaitable[object]],
    ) -> EntryControlResult:
        """Pause entry: hủy order ACCEPTED/PARTIALLY_FILLED, giải phóng reservation chưa fill.

        Giữ order UNKNOWN (gateway từ chối hủy, reservation UNKNOWN giữ budget tới reconcile),
        giữ vị thế mở và stop. Ledger + checkpoint cùng transaction có fence của caller; gateway
        thật chỉ đổi sau commit.
        """
        candidate, revision = await self._latest_candidate(uow, account_id=account_id)
        before = {order.intent_id: order for order in candidate.open_orders()}
        candidate.pause_entries()
        cancelled: list[str] = []
        released: list[UUID] = []
        for intent_id, order in sorted(before.items()):
            if order.status not in {OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED}:
                continue
            ledger_intent_id = await self._ledger.find_intent_id(
                uow, account_id=account_id, idempotency_key=order.idempotency_key
            )
            if ledger_intent_id is None:
                raise PaperLifecycleConflict("Order PAPER không có intent ledger tương ứng.")
            await self._ledger.cancel_remainder(
                uow, intent_id=ledger_intent_id, occurred_at=occurred_at
            )
            cancelled.append(intent_id)
            if order.filled_quantity == 0:
                await release_reservation(ledger_intent_id)
                released.append(ledger_intent_id)
        return await self._append_control_checkpoint(
            uow,
            account_id=account_id,
            candidate=candidate,
            previous_revision=revision,
            event_key=event_key,
            occurred_at=occurred_at,
            fencing_token=fencing_token,
            cancelled=tuple(cancelled),
            released=tuple(released),
        )

    async def apply_entry_resume(
        self,
        uow: UnitOfWork,
        *,
        account_id: UUID,
        event_key: str,
        occurred_at: datetime,
        fencing_token: FencingToken,
    ) -> EntryControlResult:
        """Mở lại entry sau resume/release đã commit; không đụng order/vị thế hiện có."""
        candidate, revision = await self._latest_candidate(uow, account_id=account_id)
        candidate.resume_entries()
        return await self._append_control_checkpoint(
            uow,
            account_id=account_id,
            candidate=candidate,
            previous_revision=revision,
            event_key=event_key,
            occurred_at=occurred_at,
            fencing_token=fencing_token,
            cancelled=(),
            released=(),
        )

    async def close_position_for_operation(
        self,
        uow: UnitOfWork,
        *,
        account_id: UUID,
        position_id: str,
        operation_id: UUID,
        reference_price: Decimal,
        closed_at: datetime,
        fencing_token: FencingToken,
    ) -> FlattenCloseResult:
        """Đóng vị thế bằng mark đã xác nhận, ghi fill/trade/checkpoint cùng UoW."""
        if not reference_price.is_finite() or reference_price <= 0:
            raise PaperLifecycleConflict("Flatten reference price không hợp lệ.")
        if closed_at.tzinfo is None or closed_at.utcoffset() is None:
            raise PaperLifecycleConflict("Flatten close time cần timezone.")
        if self._checkpoints is None:
            raise PaperLifecycleConflict("Chưa cấu hình PAPER checkpoint repository.")
        candidate, _revision = await self._latest_candidate(uow, account_id=account_id)
        position = candidate.position(position_id)
        if position is None:
            raise PaperLifecycleConflict("Flatten position không tồn tại trong checkpoint.")
        if position.is_closed:
            return FlattenCloseResult(position_id, True, None, True)
        order = candidate.order(position_id)
        intent_id = await self._ledger.find_intent_id(
            uow, account_id=account_id, idempotency_key=order.idempotency_key
        )
        if intent_id is None:
            raise PaperLifecycleConflict("Flatten position thiếu intent ledger.")
        trade_id = await self._ledger.find_open_trade_id(uow, intent_id=intent_id)
        if trade_id is None:
            raise PaperLifecycleConflict("Flatten position thiếu trade đang mở.")
        event_key = (
            f"flatten:{operation_id}:{hashlib.sha256(position_id.encode()).hexdigest()[:16]}:"
            f"{hashlib.sha256(f'{position.quantity}:{reference_price}:{closed_at.isoformat()}'.encode()).hexdigest()[:16]}"
        )
        receipt = candidate.close_position(
            position_id,
            position.quantity,
            reference_price=reference_price,
            closed_at=closed_at,
            idempotency_key=event_key,
        )
        fill = receipt.fill
        if fill is None or receipt.filled_quantity <= 0:
            raise PaperLifecycleConflict("Flatten close không tạo exit fill.")
        appended = await self._ledger.append_exit_fill(
            uow,
            intent_id=intent_id,
            fill_key=fill.fill_id,
            bar_key=fill.bar_key,
            fill_policy_version=fill.fill_policy_version,
            quantity=fill.quantity,
            price=fill.execution_price,
            fee_amount=fill.fee_cost,
            slippage_amount=fill.slippage_cost,
            occurred_at=fill.filled_at,
            exit_reason="FLATTEN_OPERATION",
        )
        trade_closed = False
        if appended and receipt.position.is_closed:
            await self._ledger.close_trade(
                uow,
                trade_id=trade_id,
                gross_pnl=receipt.position.gross_realized_pnl,
                closed_at=closed_at,
            )
            trade_closed = True
        snapshot = candidate.export_state()
        event_hash = hashlib.sha256(
            f"{event_key}:{reference_price}:{closed_at.isoformat()}".encode()
        ).hexdigest()
        checkpoint = await self._checkpoints.append(
            uow,
            account_id=account_id,
            event_key=event_key,
            event_hash=event_hash,
            snapshot=snapshot,
            occurred_at=closed_at,
            fencing_token=fencing_token,
        )
        uow.after_commit(lambda: self._gateway.replace_state(checkpoint.snapshot))
        return FlattenCloseResult(
            position_id, receipt.position.is_closed, fill.fill_id, trade_closed
        )

    async def apply_funding_settlement(
        self,
        uow: UnitOfWork,
        *,
        account_id: UUID,
        paper_position_id: str,
        ledger_intent_id: UUID,
        trade_id: UUID,
        settlement: FundingSettlement,
        currency: str,
        fencing_token: FencingToken | None,
    ) -> FundingLifecycleResult:
        """Ghi một kỳ funding đã chốt: gateway + ``trade_cost`` FUNDING + checkpoint cùng UoW.

        Dòng tiền tính theo **khối lượng còn mở tại mốc funding** đọc từ fill ledger (không theo
        khối lượng hiện tại, vì kỳ có thể được ghi muộn sau khi đã chốt lời từng phần). Checkpoint
        dùng scope funding riêng (`_funding_event_scope`): cursor nến của vòng thị trường là
        ``max(event_at)`` theo scope vị thế, nên ghi mốc funding vào scope đó sẽ làm bỏ qua nến
        trước mốc. Gateway thật chỉ đổi sau commit.
        """
        if self._checkpoints is None:
            raise PaperLifecycleConflict("Chưa cấu hình PAPER checkpoint repository.")
        candidate, _revision = await self._latest_candidate(uow, account_id=account_id)
        position = candidate.position(paper_position_id)
        if position is None:
            raise PaperLifecycleConflict("Checkpoint không có position cần ghi funding.")
        if position.symbol != settlement.symbol:
            raise PaperLifecycleConflict("Funding settlement khác symbol của vị thế.")
        event_id = settlement.event_id
        if event_id in position.funding_event_ids:
            return FundingLifecycleResult(position, event_id, Decimal(0), Decimal(0), False)
        if position.is_closed:
            raise PaperLifecycleConflict("Không ghi funding cho vị thế đã đóng.")
        quantity = await self._ledger.open_quantity_at(
            uow, intent_id=ledger_intent_id, at=settlement.funding_time
        )
        if quantity <= 0:
            raise PaperLifecycleConflict("Vị thế không mở tại mốc funding.")
        amount = settled_funding_amount(
            direction=position.direction,
            quantity=quantity,
            contract_multiplier=position.contract_multiplier,
            settlement=settlement,
        )
        updated = candidate.apply_funding_event(paper_position_id, event_id, amount)
        await self._ledger.append_trade_cost(
            uow,
            trade_id=trade_id,
            cost_key=_funding_cost_key(paper_position_id, event_id),
            cost_type="FUNDING",
            amount=amount,
            currency=currency,
            source_event_id=event_id,
            occurred_at=settlement.funding_time,
        )
        append_result = await self._checkpoints.append(
            uow,
            account_id=account_id,
            event_key=_funding_event_key(paper_position_id, event_id),
            event_hash=_funding_hash(settlement, quantity=quantity, amount=amount),
            snapshot=candidate.export_state(),
            occurred_at=settlement.funding_time,
            event_scope=_funding_event_scope(paper_position_id, settlement.symbol),
            fencing_token=fencing_token,
        )
        uow.after_commit(lambda: self._gateway.replace_state(append_result.snapshot))
        return FundingLifecycleResult(updated, event_id, quantity, amount, True)

    async def _latest_candidate(
        self, uow: UnitOfWork, *, account_id: UUID
    ) -> tuple[PaperExecutionGateway, int]:
        if self._checkpoints is None:
            raise PaperLifecycleConflict("Chưa cấu hình PAPER checkpoint repository.")
        await self._checkpoints.lock_account(uow, account_id=account_id)
        latest = await self._checkpoints.load_latest(uow, account_id=account_id)
        if latest is None:
            raise PaperLifecycleConflict("PAPER account chưa có checkpoint để áp control.")
        revision, snapshot = latest
        candidate = await self._restore_verified(uow, account_id=account_id, snapshot=snapshot)
        return candidate, revision

    async def _append_control_checkpoint(
        self,
        uow: UnitOfWork,
        *,
        account_id: UUID,
        candidate: PaperExecutionGateway,
        previous_revision: int,
        event_key: str,
        occurred_at: datetime,
        fencing_token: FencingToken,
        cancelled: tuple[str, ...],
        released: tuple[UUID, ...],
    ) -> EntryControlResult:
        if self._checkpoints is None:  # pragma: no cover - _latest_candidate đã kiểm
            raise PaperLifecycleConflict("Chưa cấu hình PAPER checkpoint repository.")
        append_result = await self._checkpoints.append(
            uow,
            account_id=account_id,
            event_key=event_key,
            event_hash=hashlib.sha256(event_key.encode()).hexdigest(),
            snapshot=candidate.export_state(),
            occurred_at=occurred_at,
            event_scope=None,
            fencing_token=fencing_token,
        )
        uow.after_commit(lambda: self._gateway.replace_state(append_result.snapshot))
        return EntryControlResult(
            entries_paused=candidate.entries_paused,
            cancelled_intent_ids=cancelled,
            released_reservation_intent_ids=released,
            checkpoint_revision=max(append_result.revision, previous_revision),
            gateway=candidate,
            duplicate=append_result.duplicate,
        )

    async def submit_approved(
        self,
        uow: UnitOfWork,
        *,
        account_id: UUID,
        result: object,
        evaluated_at: datetime,
        idempotency_key: str,
        strategy_release_id: UUID,
        feature_snapshot_id: str,
        risk_decision_id: UUID,
        risk_reservation_id: UUID,
        quote_asset: str,
        evidence: dict[str, object],
        bot_decision_id: UUID | None = None,
        fencing_token: FencingToken | None = None,
    ) -> PaperSubmissionResult:
        """Ghi intent/checkpoint nguyên tử; state ứng viên chỉ công bố sau commit."""
        if self._checkpoints is None:
            raise PaperLifecycleConflict("Chưa cấu hình PAPER checkpoint repository.")
        plan = getattr(result, "plan", None)
        strategy_result = getattr(result, "strategy_result", None)
        risk_decision = getattr(result, "risk_decision", None)
        outcome = getattr(getattr(result, "outcome", None), "value", None)
        if (
            outcome != "RISK_APPROVED"
            or not isinstance(plan, TradePlan)
            or not bool(getattr(risk_decision, "approved", False))
            or strategy_result is None
            or not idempotency_key.strip()
        ):
            raise PaperLifecycleConflict("Chỉ risk-approved plan hợp lệ mới được submit PAPER.")
        await self._checkpoints.lock_account(uow, account_id=account_id)
        latest = await self._checkpoints.load_latest(uow, account_id=account_id)
        if latest is None:
            candidate = PaperExecutionGateway(self._gateway.policy)
            if self._gateway.export_state() != candidate.export_state():
                raise PaperLifecycleConflict(
                    "Không có checkpoint nhưng gateway có state; từ chối ghi đè lineage."
                )
        else:
            _, latest_snapshot = latest
            candidate = await self._restore_verified(
                uow, account_id=account_id, snapshot=latest_snapshot
            )
        order = candidate.submit(
            plan,
            idempotency_key,
            submitted_at=evaluated_at,
            eligible_after=getattr(strategy_result, "eligible_after", None),
        )
        intent = await self._ledger.create_intent(
            uow,
            account_id=account_id,
            idempotency_key=idempotency_key,
            plan_hash=plan.plan_hash,
            settings_version_id=UUID(str(plan.settings_version_id)),
            strategy_release_id=strategy_release_id,
            strategy_release_hash=str(plan.release_content_hash),
            feature_snapshot_id=feature_snapshot_id,
            candidate_id=str(plan.candidate_id),
            risk_decision_id=risk_decision_id,
            risk_reservation_id=risk_reservation_id,
            bot_decision_id=bot_decision_id,
            symbol=plan.symbol,
            side=plan.direction.upper(),
            quote_asset=quote_asset,
            quantity=plan.quantity,
            created_at=evaluated_at,
            evidence=evidence,
        )
        snapshot = candidate.export_state()
        event_hash = hashlib.sha256(
            f"{idempotency_key}:{plan.plan_hash}:{evaluated_at.isoformat()}".encode()
        ).hexdigest()
        append_result = await self._checkpoints.append(
            uow,
            account_id=account_id,
            event_key=f"submit:{idempotency_key}",
            event_hash=event_hash,
            snapshot=snapshot,
            occurred_at=evaluated_at,
            event_scope=None,
            fencing_token=fencing_token,
        )
        uow.after_commit(lambda: self._gateway.replace_state(append_result.snapshot))
        return PaperSubmissionResult(order, intent.intent_id, intent.duplicate)

    async def apply_entry_market_event(
        self,
        uow: UnitOfWork,
        *,
        paper_intent_id: str,
        ledger_intent_id: UUID,
        bar: PaperBar,
        available_quantity: Decimal | None = None,
        account_id: UUID | None = None,
        fencing_token: FencingToken | None = None,
    ) -> EntryLifecycleResult:
        """Khớp lệnh PAPER và ghi mọi fill/position event theo khóa ổn định.

        Caller phải bao toàn bộ thao tác bằng cùng một UnitOfWork để fill,
        transition và trade cùng commit hoặc rollback.
        """
        if self._checkpoints is not None:
            if account_id is None:
                raise PaperLifecycleConflict("Checkpoint lifecycle cần account_id.")
            await self._checkpoints.lock_account(uow, account_id=account_id)
            latest = await self._checkpoints.load_latest(uow, account_id=account_id)
            if latest is None:
                raise PaperLifecycleConflict("PAPER account chưa có checkpoint để tiếp tục.")
            _, current_snapshot = latest
            candidate = await self._restore_verified(
                uow, account_id=account_id, snapshot=current_snapshot
            )
            candidate_coordinator = PaperLifecycleCoordinator(candidate, self._ledger)
            result = await candidate_coordinator.apply_entry_market_event(
                uow,
                paper_intent_id=paper_intent_id,
                ledger_intent_id=ledger_intent_id,
                bar=bar,
                available_quantity=available_quantity,
            )
            snapshot = candidate.export_state()
            append_result = await self._checkpoints.append(
                uow,
                account_id=account_id,
                event_key=_market_event_key("market", paper_intent_id, bar),
                event_hash=_market_bar_hash(bar),
                snapshot=snapshot,
                occurred_at=bar.opened_at,
                event_scope=_market_event_scope(paper_intent_id, bar.symbol),
                fencing_token=fencing_token,
            )
            uow.after_commit(lambda: self._gateway.replace_state(append_result.snapshot))
            return result

        self._gateway.order(paper_intent_id)
        orders = self._gateway.apply_market_event(
            bar, available_quantity=available_quantity, intent_id=paper_intent_id
        )
        order = next((item for item in orders if item.intent_id == paper_intent_id), None)
        if order is None:
            raise PaperLifecycleConflict("Market event không trả về paper intent được yêu cầu.")
        if order.status not in {
            OrderStatus.ACCEPTED,
            OrderStatus.PARTIALLY_FILLED,
            OrderStatus.FILLED,
            OrderStatus.CANCELLED,
            OrderStatus.EXPIRED,
            OrderStatus.UNKNOWN,
        }:
            raise PaperLifecycleConflict("Paper order có trạng thái không được hỗ trợ.")

        persisted_count = 0
        trade_id: UUID | None = None
        prior_quantity = Decimal(0)
        first_fill_time: datetime | None = None
        for fill_index, fill in enumerate(order.fills):
            first_fill_time = first_fill_time or fill.filled_at
            inserted = await self._ledger.append_fill(
                uow,
                intent_id=ledger_intent_id,
                fill_key=fill.fill_id,
                bar_key=fill.bar_key,
                fill_policy_version=fill.fill_policy_version,
                quantity=fill.quantity,
                price=fill.execution_price,
                fee_amount=fill.fee_cost,
                slippage_amount=fill.slippage_cost,
                occurred_at=fill.filled_at,
            )
            persisted_count += int(inserted)
            prior_quantity += fill.quantity
            await self._ledger.append_position_event(
                uow,
                intent_id=ledger_intent_id,
                event_key=f"entry-fill:{fill.fill_id}",
                event_type="OPENED" if fill_index == 0 else "INCREASED",
                quantity=prior_quantity,
                occurred_at=fill.filled_at,
                payload={
                    "bar_key": fill.bar_key,
                    "fill_key": fill.fill_id,
                    "fill_policy_version": fill.fill_policy_version,
                },
            )
        if first_fill_time is not None:
            trade = await self._ledger.open_trade(
                uow, intent_id=ledger_intent_id, opened_at=first_fill_time
            )
            trade_id = trade.trade_id
        if order.status in {
            OrderStatus.CANCELLED,
            OrderStatus.EXPIRED,
            OrderStatus.UNKNOWN,
        }:
            await self._ledger.record_order_transition(
                uow,
                intent_id=ledger_intent_id,
                status=order.status.value,
                occurred_at=bar.closed_at,
            )
        if trade_id is not None and persisted_count > 0:
            await self._ledger.transfer_reservation_to_open_trade(
                uow, intent_id=ledger_intent_id, trade_id=trade_id
            )
        elif order.status in {OrderStatus.CANCELLED, OrderStatus.EXPIRED}:
            await self._ledger.release_reservation_for_terminal_no_fill(
                uow, intent_id=ledger_intent_id
            )
        elif order.status is OrderStatus.UNKNOWN:
            await self._ledger.mark_reservation_unknown(uow, intent_id=ledger_intent_id)
        return EntryLifecycleResult(
            order=order,
            position=self._gateway.position(paper_intent_id),
            trade_id=trade_id,
            persisted_fill_count=persisted_count,
        )

    async def monitor_market_event(
        self,
        uow: UnitOfWork,
        *,
        paper_position_id: str,
        ledger_intent_id: UUID,
        trade_id: UUID,
        position: PaperPosition,
        bar: PaperBar,
        opposing_signal: bool = False,
        atr: Decimal | None = None,
        exit_channel_level: Decimal | None = None,
        exit_feature_value: Decimal | None = None,
        strategy_bar_closed: bool = True,
        account_id: UUID | None = None,
        fencing_token: FencingToken | None = None,
        forced_exit_reason: str | None = None,
    ) -> PositionLifecycleResult:
        """Monitor stop/target/trailing và ghi EXIT fill, transition, đóng trade.

        `position` là snapshot trước event; caller giữ snapshot này cho retry cùng
        bar để gateway tái tạo chính xác fingerprint của close idempotent.
        """
        if self._checkpoints is not None:
            if account_id is None:
                raise PaperLifecycleConflict("Checkpoint lifecycle cần account_id.")
            await self._checkpoints.lock_account(uow, account_id=account_id)
            latest = await self._checkpoints.load_latest(uow, account_id=account_id)
            if latest is None:
                raise PaperLifecycleConflict("PAPER account chưa có checkpoint để tiếp tục.")
            _, current_snapshot = latest
            candidate = await self._restore_verified(
                uow, account_id=account_id, snapshot=current_snapshot
            )
            candidate_coordinator = PaperLifecycleCoordinator(candidate, self._ledger)
            candidate_position = candidate.position(paper_position_id)
            if candidate_position is None:
                raise PaperLifecycleConflict("Checkpoint không có position cần giám sát.")
            candidate_result = await candidate_coordinator.monitor_market_event(
                uow,
                paper_position_id=paper_position_id,
                ledger_intent_id=ledger_intent_id,
                trade_id=trade_id,
                position=candidate_position,
                bar=bar,
                opposing_signal=opposing_signal,
                atr=atr,
                exit_channel_level=exit_channel_level,
                exit_feature_value=exit_feature_value,
                strategy_bar_closed=strategy_bar_closed,
                forced_exit_reason=forced_exit_reason,
            )
            snapshot = candidate.export_state()
            append_result = await self._checkpoints.append(
                uow,
                account_id=account_id,
                event_key=_market_event_key("monitor", paper_position_id, bar),
                event_hash=_market_bar_hash(bar),
                snapshot=snapshot,
                occurred_at=bar.opened_at,
                event_scope=_market_event_scope(paper_position_id, bar.symbol),
                fencing_token=fencing_token,
            )
            uow.after_commit(lambda: self._gateway.replace_state(append_result.snapshot))
            return candidate_result

        if position.position_id != paper_position_id:
            raise PaperLifecycleConflict("Position ID không khớp snapshot được cung cấp.")
        was_pending_exit = position.pending_exit_reason is not None
        result = self._gateway.monitor_position(
            position,
            bar,
            opposing_signal=opposing_signal,
            atr=atr,
            exit_channel_level=exit_channel_level,
            exit_feature_value=exit_feature_value,
            strategy_bar_closed=strategy_bar_closed,
            forced_exit_reason=forced_exit_reason,
        )
        if result.partial_exit is not None:
            # SIG-3 lát 2: chốt lời một phần. Gateway đã đóng phần này với khóa theo chỉ số mục
            # tiêu; gọi lại cùng khóa (idempotent) để lấy fill rồi ghi ledger: fill EXIT + sự kiện
            # REDUCED (ledger tự ghi) và STOP_UPDATED nếu dời stop về entry. Trade vẫn mở.
            partial = result.partial_exit
            receipt = self._gateway.close_position(
                position.position_id,
                partial.quantity,
                reference_price=partial.reference_price,
                closed_at=bar.closed_at,
                idempotency_key=f"exit:{position.position_id}:{bar.bar_key}:TP{partial.target_index}",
            )
            fill = receipt.fill
            if fill is None:
                raise PaperLifecycleConflict("Gateway chốt một phần nhưng không tạo exit fill.")
            appended = await self._ledger.append_exit_fill(
                uow,
                intent_id=ledger_intent_id,
                fill_key=fill.fill_id,
                bar_key=fill.bar_key,
                fill_policy_version=fill.fill_policy_version,
                quantity=fill.quantity,
                price=fill.execution_price,
                fee_amount=fill.fee_cost,
                slippage_amount=fill.slippage_cost,
                occurred_at=fill.filled_at,
                exit_reason=f"TAKE_PROFIT_{partial.target_index}",
            )
            if partial.new_stop is not None:
                await self._ledger.append_position_event(
                    uow,
                    intent_id=ledger_intent_id,
                    event_key=f"stop-update:{position.position_id}:{bar.bar_key}",
                    event_type="STOP_UPDATED",
                    quantity=result.position.quantity,
                    occurred_at=bar.closed_at,
                    payload={
                        "bar_key": bar.bar_key,
                        "stop_price": str(partial.new_stop),
                        "reason": f"BREAKEVEN_AFTER_TP{partial.target_index}",
                    },
                )
            return PositionLifecycleResult(result.position, fill, appended, False, result)
        if result.exit_reason is None:
            if result.position.stop_price != position.stop_price:
                await self._ledger.append_position_event(
                    uow,
                    intent_id=ledger_intent_id,
                    event_key=f"stop-update:{position.position_id}:{bar.bar_key}",
                    event_type="STOP_UPDATED",
                    quantity=result.position.quantity,
                    occurred_at=bar.closed_at,
                    payload={
                        "bar_key": bar.bar_key,
                        "stop_price": str(result.position.stop_price),
                    },
                )
            return PositionLifecycleResult(result.position, None, False, False, result)

        if result.exit_reference_price is None:
            raise PaperLifecycleConflict("Exit reason cần giá tham chiếu để tạo fill.")
        exit_at = bar.opened_at if was_pending_exit else bar.closed_at
        close_key = f"exit:{position.position_id}:{bar.bar_key}:{result.exit_reason}"
        receipt = self._gateway.close_position(
            position.position_id,
            position.quantity,
            reference_price=result.exit_reference_price,
            closed_at=exit_at,
            idempotency_key=close_key,
        )
        fill = receipt.fill
        if fill is None:
            raise PaperLifecycleConflict("Gateway đóng vị thế nhưng không tạo exit fill.")
        appended = await self._ledger.append_exit_fill(
            uow,
            intent_id=ledger_intent_id,
            fill_key=fill.fill_id,
            # Cùng `bar_key` với fill trong snapshot (khóa close chứa bar thị trường) để đối soát
            # recovery khớp sau khi đóng vị thế (lỗi tiềm ẩn phát hiện ở E2E MB-05).
            bar_key=fill.bar_key,
            fill_policy_version=fill.fill_policy_version,
            quantity=fill.quantity,
            price=fill.execution_price,
            fee_amount=fill.fee_cost,
            slippage_amount=fill.slippage_cost,
            occurred_at=fill.filled_at,
            exit_reason=result.exit_reason,
        )
        trade_closed = False
        if appended and receipt.position.is_closed:
            await self._ledger.close_trade(
                uow,
                trade_id=trade_id,
                gross_pnl=receipt.position.gross_realized_pnl,
                closed_at=exit_at,
            )
            trade_closed = True
        return PositionLifecycleResult(result.position, fill, appended, trade_closed, result)

    async def cancel_or_expire_entry(
        self,
        uow: UnitOfWork,
        *,
        account_id: UUID,
        paper_intent_id: str,
        target_status: OrderStatus,
        reason: str,
        occurred_at: datetime,
        fencing_token: FencingToken | None = None,
    ) -> OrderTransitionLifecycleResult:
        """Hủy hoặc hết hạn phần dư entry có lý do, giải phóng reservation nếu chưa khớp (RL9)."""
        if target_status not in {OrderStatus.CANCELLED, OrderStatus.EXPIRED}:
            raise PaperLifecycleConflict("Chỉ hỗ trợ chuyển trạng thái CANCELLED hoặc EXPIRED.")
        if len(reason.strip()) < 3:
            raise PaperLifecycleConflict("Hủy/hết hạn order cần lý do tối thiểu 3 ký tự.")
        if occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
            raise PaperLifecycleConflict("Thời điểm chuyển trạng thái cần có timezone.")
        if self._checkpoints is None:
            raise PaperLifecycleConflict("Chưa cấu hình PAPER checkpoint repository.")

        candidate, _revision = await self._latest_candidate(uow, account_id=account_id)
        try:
            current_order = candidate.order(paper_intent_id)
        except IntentConflict as exc:
            raise PaperLifecycleConflict(str(exc)) from exc
        ledger_intent_id = await self._ledger.find_intent_id(
            uow, account_id=account_id, idempotency_key=current_order.idempotency_key
        )
        if ledger_intent_id is None:
            raise PaperLifecycleConflict("Order PAPER không có intent ledger tương ứng.")
        if current_order.status is target_status:
            return OrderTransitionLifecycleResult(current_order, ledger_intent_id, False, False)

        try:
            updated_order = (
                candidate.cancel_unfilled(paper_intent_id)
                if target_status is OrderStatus.CANCELLED
                else candidate.expire_unfilled(paper_intent_id)
            )
        except IntentConflict as exc:
            raise PaperLifecycleConflict(str(exc)) from exc

        transitioned = await self._ledger.record_order_transition(
            uow,
            intent_id=ledger_intent_id,
            status=target_status.value,
            occurred_at=occurred_at,
        )
        reservation_released = False
        if transitioned and updated_order.filled_quantity == 0:
            await self._ledger.release_reservation_for_terminal_no_fill(
                uow, intent_id=ledger_intent_id
            )
            reservation_released = True

        event_key = f"order-terminal:{target_status.value.lower()}:{paper_intent_id}"
        event_hash = hashlib.sha256(
            f"{event_key}:{reason.strip()}:{occurred_at.isoformat()}".encode()
        ).hexdigest()
        checkpoint = await self._checkpoints.append(
            uow,
            account_id=account_id,
            event_key=event_key,
            event_hash=event_hash,
            snapshot=candidate.export_state(),
            occurred_at=occurred_at,
            fencing_token=fencing_token,
        )
        uow.after_commit(lambda: self._gateway.replace_state(checkpoint.snapshot))
        return OrderTransitionLifecycleResult(
            updated_order, ledger_intent_id, transitioned, reservation_released
        )

    async def mark_order_unknown(
        self,
        uow: UnitOfWork,
        *,
        account_id: UUID,
        paper_intent_id: str,
        reason: str,
        occurred_at: datetime,
        fencing_token: FencingToken | None = None,
    ) -> OrderTransitionLifecycleResult:
        """Đánh dấu order PAPER ở trạng thái UNKNOWN và giữ nguyên quota cho tới reconcile."""
        if len(reason.strip()) < 3:
            raise PaperLifecycleConflict("Đánh dấu UNKNOWN cần lý do tối thiểu 3 ký tự.")
        if occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
            raise PaperLifecycleConflict("Thời điểm chuyển UNKNOWN cần có timezone.")
        if self._checkpoints is None:
            raise PaperLifecycleConflict("Chưa cấu hình PAPER checkpoint repository.")

        candidate, _revision = await self._latest_candidate(uow, account_id=account_id)
        try:
            current_order = candidate.order(paper_intent_id)
        except IntentConflict as exc:
            raise PaperLifecycleConflict(str(exc)) from exc
        ledger_intent_id = await self._ledger.find_intent_id(
            uow, account_id=account_id, idempotency_key=current_order.idempotency_key
        )
        if ledger_intent_id is None:
            raise PaperLifecycleConflict("Order PAPER không có intent ledger tương ứng.")
        if current_order.status is OrderStatus.UNKNOWN:
            return OrderTransitionLifecycleResult(current_order, ledger_intent_id, False, False)

        try:
            unknown_order = candidate.mark_unknown(paper_intent_id)
        except IntentConflict as exc:
            raise PaperLifecycleConflict(str(exc)) from exc

        transitioned = await self._ledger.record_order_transition(
            uow,
            intent_id=ledger_intent_id,
            status=OrderStatus.UNKNOWN.value,
            occurred_at=occurred_at,
        )
        if transitioned:
            await self._ledger.mark_reservation_unknown(uow, intent_id=ledger_intent_id)

        event_key = f"order-unknown:{paper_intent_id}"
        event_hash = hashlib.sha256(
            f"{event_key}:{reason.strip()}:{occurred_at.isoformat()}".encode()
        ).hexdigest()
        checkpoint = await self._checkpoints.append(
            uow,
            account_id=account_id,
            event_key=event_key,
            event_hash=event_hash,
            snapshot=candidate.export_state(),
            occurred_at=occurred_at,
            fencing_token=fencing_token,
        )
        uow.after_commit(lambda: self._gateway.replace_state(checkpoint.snapshot))
        return OrderTransitionLifecycleResult(unknown_order, ledger_intent_id, transitioned, False)

    async def reconcile_unknown_order(
        self,
        uow: UnitOfWork,
        *,
        account_id: UUID,
        paper_intent_id: str,
        order_absent: bool,
        evidence_id: str,
        reason: str,
        occurred_at: datetime,
        fencing_token: FencingToken | None = None,
    ) -> UnknownReconcileResult:
        """Giải phóng order UNKNOWN chỉ khi có chứng cứ đối soát ``evidence_id`` (RL9)."""
        clean_evidence = evidence_id.strip()
        if not clean_evidence or len(reason.strip()) < 3:
            raise PaperLifecycleConflict(
                "Reconcile UNKNOWN bắt buộc có evidence_id và lý do tối thiểu 3 ký tự."
            )
        if occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
            raise PaperLifecycleConflict("Thời điểm reconcile cần có timezone.")
        if self._checkpoints is None:
            raise PaperLifecycleConflict("Chưa cấu hình PAPER checkpoint repository.")

        candidate, _revision = await self._latest_candidate(uow, account_id=account_id)
        try:
            current_order = candidate.order(paper_intent_id)
        except IntentConflict as exc:
            raise PaperLifecycleConflict(str(exc)) from exc
        ledger_intent_id = await self._ledger.find_intent_id(
            uow, account_id=account_id, idempotency_key=current_order.idempotency_key
        )
        if ledger_intent_id is None:
            raise PaperLifecycleConflict("Order PAPER không có intent ledger tương ứng.")
        if current_order.status in {OrderStatus.CANCELLED, OrderStatus.EXPIRED}:
            return UnknownReconcileResult(current_order, ledger_intent_id, False, False)
        if current_order.status is not OrderStatus.UNKNOWN:
            raise PaperLifecycleConflict("Chỉ intent UNKNOWN mới được reconcile.")
        if not order_absent:
            return UnknownReconcileResult(current_order, ledger_intent_id, False, False)

        resolved_order = candidate.resolve_unknown(paper_intent_id, order_absent=True)
        await self._ledger.cancel_remainder(
            uow, intent_id=ledger_intent_id, occurred_at=occurred_at
        )
        reservation_released = False
        if resolved_order.filled_quantity == 0:
            await self._ledger.release_reservation_for_terminal_no_fill(
                uow, intent_id=ledger_intent_id
            )
            reservation_released = True

        event_key = f"reconcile-unknown:{paper_intent_id}:{clean_evidence}"
        event_hash = hashlib.sha256(
            f"{event_key}:{reason.strip()}:{occurred_at.isoformat()}".encode()
        ).hexdigest()
        checkpoint = await self._checkpoints.append(
            uow,
            account_id=account_id,
            event_key=event_key,
            event_hash=event_hash,
            snapshot=candidate.export_state(),
            occurred_at=occurred_at,
            fencing_token=fencing_token,
        )
        uow.after_commit(lambda: self._gateway.replace_state(checkpoint.snapshot))
        return UnknownReconcileResult(resolved_order, ledger_intent_id, True, reservation_released)

    async def submit_independent_reduce_only(
        self,
        uow: UnitOfWork,
        *,
        account_id: UUID,
        position_id: str,
        quantity: Decimal,
        reference_price: Decimal,
        idempotency_key: str,
        reason: str,
        occurred_at: datetime,
        fencing_token: FencingToken | None = None,
    ) -> ReduceOnlyLifecycleResult:
        """Thực thi lệnh reduce-only độc lập (giảm/đóng vị thế mở) kèm ledger & checkpoint."""
        clean_key = idempotency_key.strip()
        if not clean_key or len(reason.strip()) < 3:
            raise PaperLifecycleConflict("Lệnh reduce-only cần idempotency_key và lý do hợp lệ.")
        if not quantity.is_finite() or quantity <= 0:
            raise PaperLifecycleConflict("Khối lượng reduce-only phải dương.")
        if not reference_price.is_finite() or reference_price <= 0:
            raise PaperLifecycleConflict("Giá tham chiếu reduce-only phải dương.")
        if occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
            raise PaperLifecycleConflict("Thời điểm reduce-only cần có timezone.")
        if self._checkpoints is None:
            raise PaperLifecycleConflict("Chưa cấu hình PAPER checkpoint repository.")

        candidate, _revision = await self._latest_candidate(uow, account_id=account_id)
        position = candidate.position(position_id)
        if position is None:
            raise PaperLifecycleConflict("Không tìm thấy vị thế PAPER cho lệnh reduce-only.")
        if position.is_closed:
            return ReduceOnlyLifecycleResult(position_id, Decimal(0), Decimal(0), True, None, False)
        if quantity > position.quantity:
            raise PaperLifecycleConflict("Khối lượng reduce-only vượt quá khối lượng đang mở.")

        order = candidate.order(position_id)
        intent_id = await self._ledger.find_intent_id(
            uow, account_id=account_id, idempotency_key=order.idempotency_key
        )
        if intent_id is None:
            raise PaperLifecycleConflict("Vị thế thiếu intent ledger cho reduce-only.")
        trade_id = await self._ledger.find_open_trade_id(uow, intent_id=intent_id)
        if trade_id is None:
            raise PaperLifecycleConflict("Vị thế thiếu trade đang mở cho reduce-only.")

        event_key = f"reduce-only:{clean_key}"
        receipt = candidate.close_position(
            position_id,
            quantity,
            reference_price=reference_price,
            closed_at=occurred_at,
            idempotency_key=event_key,
        )
        fill = receipt.fill
        if fill is None or receipt.filled_quantity <= 0:
            raise PaperLifecycleConflict("Lệnh reduce-only không tạo exit fill.")
        appended = await self._ledger.append_exit_fill(
            uow,
            intent_id=intent_id,
            fill_key=fill.fill_id,
            bar_key=fill.bar_key,
            fill_policy_version=fill.fill_policy_version,
            quantity=fill.quantity,
            price=fill.execution_price,
            fee_amount=fill.fee_cost,
            slippage_amount=fill.slippage_cost,
            occurred_at=fill.filled_at,
            exit_reason=f"REDUCE_ONLY:{reason.strip()}",
        )
        trade_closed = False
        if appended and receipt.position.is_closed:
            await self._ledger.close_trade(
                uow,
                trade_id=trade_id,
                gross_pnl=receipt.position.gross_realized_pnl,
                closed_at=occurred_at,
            )
            trade_closed = True

        event_hash = hashlib.sha256(
            f"{event_key}:{quantity}:{reference_price}:{occurred_at.isoformat()}".encode()
        ).hexdigest()
        checkpoint = await self._checkpoints.append(
            uow,
            account_id=account_id,
            event_key=event_key,
            event_hash=event_hash,
            snapshot=candidate.export_state(),
            occurred_at=occurred_at,
            fencing_token=fencing_token,
        )
        uow.after_commit(lambda: self._gateway.replace_state(checkpoint.snapshot))
        return ReduceOnlyLifecycleResult(
            position_id=position_id,
            reduced_quantity=fill.quantity,
            remaining_quantity=receipt.position.quantity,
            closed=receipt.position.is_closed,
            fill_key=fill.fill_id,
            trade_closed=trade_closed,
        )


def _market_bar_hash(bar: PaperBar) -> str:
    """Tạo hash xác định từ payload nến để bảo vệ khóa retry."""
    payload = {
        "symbol": bar.symbol,
        "bar_key": bar.bar_key,
        "opened_at": bar.opened_at.isoformat(),
        "closed_at": bar.closed_at.isoformat(),
        "available_at": bar.available_at.isoformat(),
        "open": str(bar.open),
        "high": str(bar.high),
        "low": str(bar.low),
        "close": str(bar.close),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _market_event_scope(intent_id: str, symbol: str) -> str:
    """Tạo khóa scope ngắn, ổn định cho cursor theo intent và symbol."""
    return hashlib.sha256(f"{intent_id}:{symbol}".encode()).hexdigest()


def _market_event_key(kind: str, intent_id: str, bar: PaperBar) -> str:
    """Tạo event key ngắn từ tuple đầy đủ để không vượt giới hạn DB."""
    identity = json.dumps([kind, intent_id, bar.symbol, bar.bar_key], separators=(",", ":"))
    return f"paper:v1:{kind}:{hashlib.sha256(identity.encode()).hexdigest()}"


def _funding_event_scope(intent_id: str, symbol: str) -> str:
    """Scope checkpoint funding, tách khỏi scope cursor nến `_market_event_scope`."""
    return hashlib.sha256(f"funding:{intent_id}:{symbol}".encode()).hexdigest()


def _funding_event_key(intent_id: str, event_id: str) -> str:
    """Event key checkpoint funding ngắn, xác định theo vị thế và kỳ funding."""
    identity = json.dumps(["funding", intent_id, event_id], separators=(",", ":"))
    return f"paper:v1:funding:{hashlib.sha256(identity.encode()).hexdigest()}"


def _funding_cost_key(intent_id: str, event_id: str) -> str:
    """Khóa idempotent của `trade_cost` FUNDING (≤ 240 ký tự với mọi ID)."""
    identity = json.dumps([intent_id, event_id], separators=(",", ":"))
    return f"funding:{hashlib.sha256(identity.encode()).hexdigest()}"


def _funding_hash(settlement: FundingSettlement, *, quantity: Decimal, amount: Decimal) -> str:
    """Hash payload kỳ funding + khối lượng/dòng tiền đã tính để bảo vệ khóa retry."""
    payload = {
        "event_id": settlement.event_id,
        "funding_rate": str(settlement.funding_rate),
        "mark_price": str(settlement.mark_price),
        "quantity": str(quantity),
        "amount": str(amount),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
