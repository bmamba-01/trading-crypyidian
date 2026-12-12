"""Bảng chủ sở hữu outbox, archiver cho sự kiện chỉ-lưu-trữ và retention an toàn (CRY-238)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from trading_bot.adapters.database.models import OutboxEvent
from trading_bot.application.outbox import OutboxRepository
from trading_bot.application.outbox_catalog import (
    ARCHIVE_ONLY_OUTBOX_CONSUMER,
    ARCHIVE_ONLY_OUTBOX_EVENT_TYPES,
    MANAGED_OUTBOX_EVENT_TYPES,
    OUTBOX_EVENT_CATALOG,
    OutboxEventDisposition,
)

ARCHIVE_CONSUMER_NAME = ARCHIVE_ONLY_OUTBOX_CONSUMER


class OutboxConsumerKind(StrEnum):
    """Phân loại chủ sở hữu tiêu thụ cho từng ``event_type`` trong ``outbox_event``."""

    BUSINESS_CONSUMER = "BUSINESS_CONSUMER"
    ALERT_DISPATCHER = "ALERT_DISPATCHER"
    ARCHIVE_ONLY = "ARCHIVE_ONLY"


@dataclass(frozen=True, slots=True)
class OutboxConsumerOwnership:
    """Khai báo chủ sở hữu, cơ chế tiêu thụ và chính sách lưu giữ outbox."""

    event_type: str
    consumer_name: str
    kind: OutboxConsumerKind
    retention: str
    description_vi: str


def _consumer_kind(disposition: OutboxEventDisposition, consumer_name: str) -> OutboxConsumerKind:
    if disposition is OutboxEventDisposition.ARCHIVE_ONLY:
        return OutboxConsumerKind.ARCHIVE_ONLY
    if consumer_name == "telegram_operational_alert_worker":
        return OutboxConsumerKind.ALERT_DISPATCHER
    return OutboxConsumerKind.BUSINESS_CONSUMER


OUTBOX_CONSUMER_REGISTRY: tuple[OutboxConsumerOwnership, ...] = tuple(
    OutboxConsumerOwnership(
        event_type=event_type,
        consumer_name=policy.consumer_name,
        kind=_consumer_kind(policy.disposition, policy.consumer_name),
        retention=policy.retention,
        description_vi=policy.rationale_vi,
    )
    for event_type, policy in OUTBOX_EVENT_CATALOG.items()
)
OUTBOX_CONSUMER_MAP: dict[str, OutboxConsumerOwnership] = {
    item.event_type: item for item in OUTBOX_CONSUMER_REGISTRY
}
ARCHIVE_ONLY_EVENT_TYPES: tuple[str, ...] = tuple(sorted(ARCHIVE_ONLY_OUTBOX_EVENT_TYPES))
ALL_REGISTERED_OUTBOX_EVENT_TYPES: tuple[str, ...] = MANAGED_OUTBOX_EVENT_TYPES


def classify_outbox_event_type(event_type: str) -> OutboxConsumerOwnership | None:
    """Trả về thông tin chủ sở hữu cho ``event_type`` đã đăng ký hoặc ``None`` nếu chưa rõ."""
    return OUTBOX_CONSUMER_MAP.get(event_type)


@dataclass(frozen=True, slots=True)
class OutboxArchiveResult:
    """Kết quả một lượt archiver xác nhận receipt cho sự kiện chỉ-lưu-trữ."""

    claimed_count: int
    acknowledged_count: int
    receipts_created: int
    failed_count: int


@dataclass(frozen=True, slots=True)
class OutboxHealthSnapshot:
    """Chỉ số lag/retry của outbox phục vụ cảnh báo vận hành OPS07A."""

    pending_count: int
    dead_count: int
    oldest_pending_lag_seconds: int
    max_attempts: int


class OutboxArchiverService:
    """Consumer archiver tiêu thụ các event chỉ-lưu-trữ (``paper.*``...) kèm ``ConsumerReceipt``."""

    def __init__(
        self,
        *,
        consumer_name: str = ARCHIVE_CONSUMER_NAME,
        event_types: tuple[str, ...] = ARCHIVE_ONLY_EVENT_TYPES,
        lease_duration: timedelta = timedelta(seconds=30),
        max_attempts: int = 5,
    ) -> None:
        self.consumer_name = consumer_name
        self.event_types = event_types
        self.lease_duration = lease_duration
        self.max_attempts = max_attempts

    async def process_once(
        self,
        session: AsyncSession,
        *,
        workspace_id: UUID,
        worker_id: str,
        now: datetime | None = None,
        limit: int = 50,
    ) -> OutboxArchiveResult:
        """Claim các sự kiện chỉ-lưu-trữ và ghi ``ConsumerReceipt`` để chuyển ``DELIVERED``."""
        current = now if now is not None else datetime.now(UTC)
        repo = OutboxRepository(session)
        events = await repo.claim_ready(
            workspace_id=workspace_id,
            worker_id=worker_id,
            now=current,
            lease_duration=self.lease_duration,
            max_attempts=self.max_attempts,
            limit=limit,
            event_types=self.event_types,
        )
        acked = 0
        receipts_created = 0
        failed = 0
        for event in events:
            ownership = classify_outbox_event_type(event.event_type)
            if ownership is None or ownership.kind is not OutboxConsumerKind.ARCHIVE_ONLY:
                await repo.record_failure(
                    workspace_id=workspace_id,
                    event_id=event.id,
                    worker_id=worker_id,
                    now=current,
                    error=ValueError("UNREGISTERED_ARCHIVE_EVENT"),
                    max_attempts=self.max_attempts,
                )
                failed += 1
                continue
            created = await repo.acknowledge(
                workspace_id=workspace_id,
                event_id=event.id,
                worker_id=worker_id,
                consumer_name=self.consumer_name,
                now=current,
            )
            acked += 1
            if created:
                receipts_created += 1
        return OutboxArchiveResult(
            claimed_count=len(events),
            acknowledged_count=acked,
            receipts_created=receipts_created,
            failed_count=failed,
        )


async def load_outbox_health_snapshot(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    now: datetime | None = None,
) -> OutboxHealthSnapshot:
    """Đọc số lượng PENDING/DEAD, attempts cao nhất và lag lâu nhất của outbox."""
    current = now if now is not None else datetime.now(UTC)
    pending_count = int(
        await session.scalar(
            select(func.count())
            .select_from(OutboxEvent)
            .where(
                OutboxEvent.workspace_id == workspace_id,
                OutboxEvent.status == "PENDING",
            )
        )
        or 0
    )
    dead_count = int(
        await session.scalar(
            select(func.count())
            .select_from(OutboxEvent)
            .where(
                OutboxEvent.workspace_id == workspace_id,
                OutboxEvent.status == "DEAD",
            )
        )
        or 0
    )
    max_attempts = int(
        await session.scalar(
            select(func.max(OutboxEvent.attempts)).where(
                OutboxEvent.workspace_id == workspace_id,
                OutboxEvent.status.in_(("PENDING", "PROCESSING", "DEAD")),
            )
        )
        or 0
    )
    oldest_pending = await session.scalar(
        select(func.min(OutboxEvent.available_at)).where(
            OutboxEvent.workspace_id == workspace_id,
            OutboxEvent.status == "PENDING",
        )
    )
    lag = (
        max(0, int((current - oldest_pending).total_seconds()))
        if isinstance(oldest_pending, datetime)
        else 0
    )
    return OutboxHealthSnapshot(
        pending_count=pending_count,
        dead_count=dead_count,
        oldest_pending_lag_seconds=lag,
        max_attempts=max_attempts,
    )
