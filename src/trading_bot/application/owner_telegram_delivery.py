"""Fan-out và retry delivery Telegram at-least-once độc lập theo từng Owner (WP-04F / CRY-480).

Nguyên tắc thiết kế:
- Mỗi ``OutboxEvent`` trong workspace được khóa cứng tập người nhận bằng một bản ghi
  ``OwnerNotificationRecipientManifest`` (kể cả khi ``recipient_count = 0``). Retry hay
  liên kết Telegram muộn (late link) tuyệt đối không mở rộng tập người nhận của sự kiện cũ.
- Mỗi Owner hợp lệ (``UserMembership.status = 'ACTIVE'``, ``RoleBinding.role = 'OWNER'``,
  ``TelegramBinding`` đã verify và chưa revoke) có một dòng ``OwnerNotificationDelivery`` độc lập.
- Trước khi gọi Telegram sender, luôn kiểm tra lại quyền/membership/binding trong DB; nếu đã bị
  revoke, inactive hoặc mất role ``OWNER`` thì chốt ``CANCELLED`` và không gửi.
- Lỗi một recipient không ảnh hưởng và không làm gửi lại recipient đã ``SENT``.
- Khi timeout/crash sau lúc request có thể đã tới Telegram, phân loại ``TELEGRAM_OUTCOME_UNKNOWN``,
  áp dụng backoff hữu hạn theo ngữ nghĩa at-least-once (có thể trùng nếu Telegram đã nhận nhưng
  không kịp ACK); mọi tin nhắn mang ``event_id`` ổn định để đối chiếu.
- Tuyệt đối không ghi ``chat_id`` hay ``telegram_user_id`` vào payload/audit.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from trading_bot.adapters.database.models import (
    ConsumerReceipt,
    OutboxEvent,
    OwnerNotificationDelivery,
    OwnerNotificationRecipientManifest,
    RoleBinding,
    TelegramBinding,
    UserMembership,
    Workspace,
)
from trading_bot.adapters.telegram.topic_sender import bind_topic
from trading_bot.application.outbox import UnitOfWork
from trading_bot.ports.telegram import TelegramMessageSender

OWNER_ROLE = "OWNER"
OWNER_NOTIFICATION_CONSUMER = "wp04f_owner_telegram_delivery"

TELEGRAM_OUTCOME_UNKNOWN = "TELEGRAM_OUTCOME_UNKNOWN"
TELEGRAM_DEFINITIVE_REJECTION = "TELEGRAM_DEFINITIVE_REJECTION"
TELEGRAM_TRANSIENT_ERROR = "TELEGRAM_TRANSIENT_ERROR"
RECIPIENT_REVOKED_OR_INELIGIBLE = "RECIPIENT_REVOKED_OR_INELIGIBLE"


class DefinitiveTelegramRejectionError(RuntimeError):
    """Lỗi từ chối vĩnh viễn từ Telegram (ví dụ HTTP 400/403 bot bị chặn); không retry."""


class AmbiguousTelegramDeliveryError(RuntimeError):
    """Kết quả gửi Telegram mơ hồ (timeout/crash sau khi gửi); retry at-least-once."""


@dataclass(frozen=True, slots=True)
class OwnerRecipientTarget:
    """Đích gửi tạm thời trong bộ nhớ; không đưa chat_id vào payload hay audit."""

    telegram_binding_id: UUID
    membership_id: UUID
    chat_id: int
    thread_id: int | None


@dataclass(frozen=True, slots=True)
class OwnerDeliveryClassification:
    """Phân loại lỗi gửi Telegram để quyết định retry hay chuyển DEAD ngay."""

    error_code: str
    retryable: bool


@dataclass(frozen=True, slots=True)
class OwnerDeliverySummary:
    """Tổng hợp kết quả một lượt fan-out và xử lý delivery theo từng Owner."""

    manifests_created: int
    deliveries_enqueued: int
    claimed: int
    sent: int
    cancelled: int
    retried: int
    dead_lettered: int


def classify_telegram_delivery_error(exc: BaseException) -> OwnerDeliveryClassification:
    """Phân biệt từ chối vĩnh viễn, kết quả mơ hồ (timeout/crash) và lỗi tạm thời."""
    if isinstance(exc, DefinitiveTelegramRejectionError):
        return OwnerDeliveryClassification(
            error_code=TELEGRAM_DEFINITIVE_REJECTION,
            retryable=False,
        )
    if isinstance(
        exc,
        (
            AmbiguousTelegramDeliveryError,
            TimeoutError,
            asyncio.TimeoutError,
            ConnectionResetError,
            BrokenPipeError,
            EOFError,
        ),
    ):
        return OwnerDeliveryClassification(
            error_code=TELEGRAM_OUTCOME_UNKNOWN,
            retryable=True,
        )
    return OwnerDeliveryClassification(
        error_code=TELEGRAM_TRANSIENT_ERROR,
        retryable=True,
    )


def compute_retry_delay(
    attempts: int,
    *,
    base_delay_seconds: int = 5,
    max_delay_seconds: int = 300,
) -> timedelta:
    """Tính exponential backoff hữu hạn cho lần thử thất bại thứ ``attempts``."""
    exponent = max(0, attempts - 1)
    seconds = min(max_delay_seconds, base_delay_seconds * (2**exponent))
    return timedelta(seconds=seconds)


async def resolve_active_owner_targets(
    session: AsyncSession,
    *,
    workspace_id: UUID,
) -> tuple[OwnerRecipientTarget, ...]:
    """Lấy danh sách Owner ACTIVE + role OWNER + TelegramBinding verified/unrevoked."""
    rows = (
        await session.execute(
            select(
                TelegramBinding.id,
                TelegramBinding.membership_id,
                TelegramBinding.telegram_user_id,
                TelegramBinding.report_thread_id,
            )
            .join(
                UserMembership,
                (UserMembership.workspace_id == TelegramBinding.workspace_id)
                & (UserMembership.id == TelegramBinding.membership_id),
            )
            .join(
                RoleBinding,
                (RoleBinding.workspace_id == UserMembership.workspace_id)
                & (RoleBinding.membership_id == UserMembership.id),
            )
            .where(
                TelegramBinding.workspace_id == workspace_id,
                TelegramBinding.verified_at.is_not(None),
                TelegramBinding.revoked_at.is_(None),
                UserMembership.status == "ACTIVE",
                func.lower(RoleBinding.role) == OWNER_ROLE.lower(),
            )
            .order_by(TelegramBinding.id.asc())
        )
    ).all()

    targets: list[OwnerRecipientTarget] = []
    seen_bindings: set[UUID] = set()
    for binding_id, membership_id, raw_tg_uid, thread_id in rows:
        if binding_id in seen_bindings:
            continue
        try:
            chat_id = int(raw_tg_uid)
        except TypeError, ValueError:
            continue
        if chat_id <= 0:
            continue
        seen_bindings.add(binding_id)
        targets.append(
            OwnerRecipientTarget(
                telegram_binding_id=binding_id,
                membership_id=membership_id,
                chat_id=chat_id,
                thread_id=thread_id,
            )
        )
    return tuple(targets)


async def recheck_owner_target(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    telegram_binding_id: UUID,
    membership_id: UUID,
) -> OwnerRecipientTarget | None:
    """Kiểm tra lại quyền Owner + membership ACTIVE + binding unrevoked ngay trước lúc gửi."""
    row = (
        await session.execute(
            select(
                TelegramBinding.id,
                TelegramBinding.membership_id,
                TelegramBinding.telegram_user_id,
                TelegramBinding.report_thread_id,
            )
            .join(
                UserMembership,
                (UserMembership.workspace_id == TelegramBinding.workspace_id)
                & (UserMembership.id == TelegramBinding.membership_id),
            )
            .join(
                RoleBinding,
                (RoleBinding.workspace_id == UserMembership.workspace_id)
                & (RoleBinding.membership_id == UserMembership.id),
            )
            .where(
                TelegramBinding.workspace_id == workspace_id,
                TelegramBinding.id == telegram_binding_id,
                TelegramBinding.membership_id == membership_id,
                TelegramBinding.verified_at.is_not(None),
                TelegramBinding.revoked_at.is_(None),
                UserMembership.status == "ACTIVE",
                func.lower(RoleBinding.role) == OWNER_ROLE.lower(),
            )
        )
    ).one_or_none()
    if row is None:
        return None
    binding_id, mem_id, raw_tg_uid, thread_id = row
    try:
        chat_id = int(raw_tg_uid)
    except TypeError, ValueError:
        return None
    if chat_id <= 0:
        return None
    return OwnerRecipientTarget(
        telegram_binding_id=binding_id,
        membership_id=mem_id,
        chat_id=chat_id,
        thread_id=thread_id,
    )


class OwnerNotificationDeliveryService:
    """Điều phối snapshot recipient và vòng đời claim/send/ack/retry theo từng Owner."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        sender: TelegramMessageSender,
        formatter: Callable[[OutboxEvent, str, str, str], str],
        worker_id: str = OWNER_NOTIFICATION_CONSUMER,
        consumer_name: str = OWNER_NOTIFICATION_CONSUMER,
        admin_base_url: str = "",
        lease_duration: timedelta = timedelta(seconds=60),
        max_attempts: int = 5,
        base_delay_seconds: int = 5,
        max_delay_seconds: int = 300,
        now_provider: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts phải >= 1.")
        self._sessions = sessions
        self._sender = sender
        self._formatter = formatter
        self._worker_id = worker_id
        self._consumer_name = consumer_name
        self._admin_base_url = admin_base_url
        self._lease_duration = lease_duration
        self._max_attempts = max_attempts
        self._base_delay_seconds = base_delay_seconds
        self._max_delay_seconds = max_delay_seconds
        self._now = now_provider

    async def ensure_snapshot_for_event(
        self,
        session: AsyncSession,
        *,
        workspace_id: UUID,
        event_id: UUID,
        now: datetime,
    ) -> tuple[OwnerNotificationRecipientManifest, bool, int]:
        """Tạo manifest + các dòng delivery một lần duy nhất (atomic/idempotent).

        Trả về ``(manifest, created_new, deliveries_enqueued)``.
        Nếu manifest đã tồn tại (kể cả ``recipient_count = 0``), giữ nguyên tập người nhận.
        """
        existing = await session.scalar(
            select(OwnerNotificationRecipientManifest).where(
                OwnerNotificationRecipientManifest.workspace_id == workspace_id,
                OwnerNotificationRecipientManifest.outbox_event_id == event_id,
            )
        )
        if existing is not None:
            return existing, False, 0

        targets = await resolve_active_owner_targets(session, workspace_id=workspace_id)
        manifest = OwnerNotificationRecipientManifest(
            id=uuid4(),
            workspace_id=workspace_id,
            outbox_event_id=event_id,
            resolved_at=now,
            recipient_count=len(targets),
        )
        try:
            async with session.begin_nested():
                session.add(manifest)
                await session.flush()
                for target in targets:
                    session.add(
                        OwnerNotificationDelivery(
                            id=uuid4(),
                            workspace_id=workspace_id,
                            manifest_id=manifest.id,
                            outbox_event_id=event_id,
                            telegram_binding_id=target.telegram_binding_id,
                            membership_id=target.membership_id,
                            state="PENDING",
                            attempts=0,
                            available_at=now,
                        )
                    )
                await session.flush()
            return manifest, True, len(targets)
        except IntegrityError:
            raced = await session.scalar(
                select(OwnerNotificationRecipientManifest).where(
                    OwnerNotificationRecipientManifest.workspace_id == workspace_id,
                    OwnerNotificationRecipientManifest.outbox_event_id == event_id,
                )
            )
            assert raced is not None
            return raced, False, 0

    async def process_workspace_once(
        self,
        *,
        workspace_id: UUID,
        event_types: Sequence[str],
        limit: int = 20,
    ) -> OwnerDeliverySummary:
        """Fan-out sự kiện mới sang recipient ledger, claim & gửi độc lập từng Owner."""
        now = self._now()
        manifests_created = 0
        deliveries_enqueued = 0
        mode = "PAPER"
        workspace_label = str(workspace_id)

        # Pha 1: Khóa cứng recipient snapshot cho các outbox event chưa có manifest
        async with UnitOfWork(self._sessions, workspace_id=workspace_id) as unit:
            ws_row = (
                await unit.session.execute(
                    select(Workspace.name, Workspace.mode).where(Workspace.id == workspace_id)
                )
            ).one_or_none()
            if ws_row is not None:
                workspace_label = ws_row.name
                mode = ws_row.mode

            existing_manifest_events = select(
                OwnerNotificationRecipientManifest.outbox_event_id
            ).where(OwnerNotificationRecipientManifest.workspace_id == workspace_id)
            replayed_events = (
                await unit.session.scalars(
                    select(OutboxEvent)
                    .where(
                        OutboxEvent.workspace_id == workspace_id,
                        OutboxEvent.event_type.in_(event_types),
                        OutboxEvent.status.in_(("PENDING", "PROCESSING")),
                        OutboxEvent.available_at <= now,
                        OutboxEvent.id.in_(existing_manifest_events),
                    )
                    .order_by(OutboxEvent.created_at.asc())
                    .limit(limit)
                )
            ).all()
            for event in replayed_events:
                # Reconcile replay without recreating recipients or resending terminal rows.
                await self._finalize_outbox_event_if_complete(
                    unit.session,
                    workspace_id=workspace_id,
                    event_id=event.id,
                    now=now,
                )
            new_events = (
                await unit.session.scalars(
                    select(OutboxEvent)
                    .where(
                        OutboxEvent.workspace_id == workspace_id,
                        OutboxEvent.event_type.in_(event_types),
                        OutboxEvent.status.in_(("PENDING", "PROCESSING")),
                        OutboxEvent.available_at <= now,
                        ~OutboxEvent.id.in_(existing_manifest_events),
                    )
                    .order_by(OutboxEvent.created_at.asc())
                    .limit(limit)
                )
            ).all()

            for event in new_events:
                manifest, created, enqueued = await self.ensure_snapshot_for_event(
                    unit.session,
                    workspace_id=workspace_id,
                    event_id=event.id,
                    now=now,
                )
                if created:
                    manifests_created += 1
                    deliveries_enqueued += enqueued
                if manifest.recipient_count == 0:
                    await self._finalize_outbox_event_if_complete(
                        unit.session,
                        workspace_id=workspace_id,
                        event_id=event.id,
                        now=now,
                    )

        # Pha 2: Claim các dòng delivery sẵn sàng bằng FOR UPDATE SKIP LOCKED
        claimed_items: list[tuple[OwnerNotificationDelivery, OutboxEvent]] = []
        async with UnitOfWork(self._sessions, workspace_id=workspace_id) as unit:
            deliveries = (
                await unit.session.scalars(
                    select(OwnerNotificationDelivery)
                    .where(
                        OwnerNotificationDelivery.workspace_id == workspace_id,
                        OwnerNotificationDelivery.attempts < self._max_attempts,
                        or_(
                            (OwnerNotificationDelivery.state == "PENDING")
                            & (OwnerNotificationDelivery.available_at <= now),
                            (OwnerNotificationDelivery.state == "PROCESSING")
                            & (OwnerNotificationDelivery.lease_expires_at <= now),
                        ),
                    )
                    .order_by(
                        OwnerNotificationDelivery.available_at.asc(),
                        OwnerNotificationDelivery.created_at.asc(),
                    )
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
            ).all()

            if deliveries:
                event_ids = {d.outbox_event_id for d in deliveries}
                events_by_id = {
                    ev.id: ev
                    for ev in (
                        await unit.session.scalars(
                            select(OutboxEvent).where(
                                OutboxEvent.workspace_id == workspace_id,
                                OutboxEvent.id.in_(event_ids),
                            )
                        )
                    ).all()
                }
                for delivery in deliveries:
                    delivery.state = "PROCESSING"
                    delivery.attempts += 1
                    delivery.lease_owner = self._worker_id
                    delivery.lease_expires_at = now + self._lease_duration
                    ev = events_by_id.get(delivery.outbox_event_id)
                    if ev is not None:
                        claimed_items.append((delivery, ev))

        sent = 0
        cancelled = 0
        retried = 0
        dead_lettered = 0

        # Pha 3: Recheck quyền & gửi Telegram ngoài transaction DB, rồi chốt từng dòng
        for delivery, event in claimed_items:
            async with UnitOfWork(self._sessions, workspace_id=workspace_id) as unit:
                target = await recheck_owner_target(
                    unit.session,
                    workspace_id=workspace_id,
                    telegram_binding_id=delivery.telegram_binding_id,
                    membership_id=delivery.membership_id,
                )
                if target is None:
                    finish_at = self._now()
                    row = await unit.session.scalar(
                        select(OwnerNotificationDelivery).where(
                            OwnerNotificationDelivery.workspace_id == workspace_id,
                            OwnerNotificationDelivery.id == delivery.id,
                        )
                    )
                    if row is not None and row.state == "PROCESSING":
                        row.state = "CANCELLED"
                        row.lease_owner = None
                        row.lease_expires_at = None
                        row.completed_at = finish_at
                        row.last_error_code = RECIPIENT_REVOKED_OR_INELIGIBLE
                    await self._finalize_outbox_event_if_complete(
                        unit.session,
                        workspace_id=workspace_id,
                        event_id=event.id,
                        now=finish_at,
                    )
                    cancelled += 1
                    continue

            message_text = self._formatter(event, mode, workspace_label, self._admin_base_url)
            send_error: BaseException | None = None
            try:
                bound_sender = bind_topic(self._sender, target.thread_id)
                await bound_sender.send_message(target.chat_id, message_text)
            except Exception as exc:  # noqa: BLE001
                send_error = exc

            finish_at = self._now()
            async with UnitOfWork(self._sessions, workspace_id=workspace_id) as unit:
                row = await unit.session.scalar(
                    select(OwnerNotificationDelivery).where(
                        OwnerNotificationDelivery.workspace_id == workspace_id,
                        OwnerNotificationDelivery.id == delivery.id,
                    )
                )
                if row is None or row.state != "PROCESSING":
                    continue

                if send_error is None:
                    row.state = "SENT"
                    row.lease_owner = None
                    row.lease_expires_at = None
                    row.completed_at = finish_at
                    row.last_error_code = None
                    sent += 1
                    unit.record_audit(
                        action="owner_notification.sent",
                        target_type="owner_notification_delivery",
                        target_id=row.id,
                        reason=f"Đã gửi thông báo sự kiện {event.event_type} tới Owner binding.",
                        after_state={
                            "event_id": str(event.id),
                            "event_type": event.event_type,
                            "binding_id": str(row.telegram_binding_id),
                            "attempts": row.attempts,
                            "state": "SENT",
                        },
                    )
                else:
                    classified = classify_telegram_delivery_error(send_error)
                    row.lease_owner = None
                    row.lease_expires_at = None
                    row.last_error_code = classified.error_code
                    if (not classified.retryable) or row.attempts >= self._max_attempts:
                        row.state = "DEAD"
                        row.completed_at = finish_at
                        dead_lettered += 1
                        unit.record_audit(
                            action="owner_notification.dead_lettered",
                            target_type="owner_notification_delivery",
                            target_id=row.id,
                            reason=(
                                f"Gửi thông báo {event.event_type} chuyển DEAD "
                                f"({classified.error_code}) sau {row.attempts} lần thử."
                            ),
                            after_state={
                                "event_id": str(event.id),
                                "event_type": event.event_type,
                                "binding_id": str(row.telegram_binding_id),
                                "attempts": row.attempts,
                                "error_code": classified.error_code,
                                "state": "DEAD",
                            },
                        )
                    else:
                        delay = compute_retry_delay(
                            row.attempts,
                            base_delay_seconds=self._base_delay_seconds,
                            max_delay_seconds=self._max_delay_seconds,
                        )
                        row.state = "PENDING"
                        row.available_at = finish_at + delay
                        retried += 1

                await self._finalize_outbox_event_if_complete(
                    unit.session,
                    workspace_id=workspace_id,
                    event_id=event.id,
                    now=finish_at,
                )

        return OwnerDeliverySummary(
            manifests_created=manifests_created,
            deliveries_enqueued=deliveries_enqueued,
            claimed=len(claimed_items),
            sent=sent,
            cancelled=cancelled,
            retried=retried,
            dead_lettered=dead_lettered,
        )

    async def _finalize_outbox_event_if_complete(
        self,
        session: AsyncSession,
        *,
        workspace_id: UUID,
        event_id: UUID,
        now: datetime,
    ) -> None:
        """Ghi ConsumerReceipt khi toàn bộ delivery của event đã ở trạng thái kết thúc."""
        states = (
            await session.scalars(
                select(OwnerNotificationDelivery.state).where(
                    OwnerNotificationDelivery.workspace_id == workspace_id,
                    OwnerNotificationDelivery.outbox_event_id == event_id,
                )
            )
        ).all()
        if any(st in ("PENDING", "PROCESSING") for st in states):
            return

        existing_receipt = await session.scalar(
            select(ConsumerReceipt.id).where(
                ConsumerReceipt.workspace_id == workspace_id,
                ConsumerReceipt.outbox_event_id == event_id,
                ConsumerReceipt.consumer_name == self._consumer_name,
            )
        )
        if existing_receipt is None:
            session.add(
                ConsumerReceipt(
                    id=uuid4(),
                    workspace_id=workspace_id,
                    outbox_event_id=event_id,
                    consumer_name=self._consumer_name,
                    processed_at=now,
                )
            )
        ev = await session.scalar(
            select(OutboxEvent).where(
                OutboxEvent.workspace_id == workspace_id,
                OutboxEvent.id == event_id,
            )
        )
        if ev is not None and ev.status in ("PENDING", "PROCESSING"):
            all_dead = bool(states) and all(st == "DEAD" for st in states)
            ev.status = "DEAD" if all_dead else "DELIVERED"
            ev.completed_at = now
            ev.lease_owner = None
            ev.lease_expires_at = None
