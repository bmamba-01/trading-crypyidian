"""Bảng chủ sở hữu outbox, archiver cho sự kiện chỉ-lưu-trữ và retention an toàn (CRY-238)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from trading_bot.adapters.database.models import (
    ConsumerReceipt,
    DatasetManifestEligibilityEventRecord,
    OutboxEvent,
    OwnerNotificationDelivery,
    OwnerNotificationRecipientManifest,
)
from trading_bot.application.operational_alert_outbox import OPERATIONAL_ALERT_EVENT_TYPES
from trading_bot.application.outbox import OutboxRepository

ARCHIVE_CONSUMER_NAME = "paper-ledger-archiver"
DEFAULT_OUTBOX_RETENTION_DAYS = 30


class OutboxConsumerKind(StrEnum):
    """Phân loại chủ sở hữu tiêu thụ cho từng ``event_type`` trong ``outbox_event``."""

    BUSINESS_CONSUMER = "BUSINESS_CONSUMER"
    ALERT_DISPATCHER = "ALERT_DISPATCHER"
    ARCHIVE_ONLY = "ARCHIVE_ONLY"


@dataclass(frozen=True, slots=True)
class OutboxConsumerOwnership:
    """Khai báo chủ sở hữu, cơ chế tiêu thụ và ngưỡng lưu trữ của một loại sự kiện outbox."""

    event_type: str
    consumer_name: str
    kind: OutboxConsumerKind
    retention_days: int
    description_vi: str


_BUSINESS_OWNERSHIPS: tuple[OutboxConsumerOwnership, ...] = (
    OutboxConsumerOwnership(
        event_type="signal.evidence.recorded.v1",
        consumer_name="bot-decision-fanout",
        kind=OutboxConsumerKind.BUSINESS_CONSUMER,
        retention_days=30,
        description_vi="Phát tán bằng chứng tín hiệu tới các bot đang theo dõi",
    ),
    OutboxConsumerOwnership(
        event_type="research.rights_changed.v1",
        consumer_name="dataset-manifest-eligibility",
        kind=OutboxConsumerKind.BUSINESS_CONSUMER,
        retention_days=90,
        description_vi="Cập nhật tính hợp lệ quyền dữ liệu trên dataset manifest",
    ),
)

_ARCHIVE_ONLY_OWNERSHIPS: tuple[OutboxConsumerOwnership, ...] = (
    OutboxConsumerOwnership(
        event_type="paper.account.seeded",
        consumer_name=ARCHIVE_CONSUMER_NAME,
        kind=OutboxConsumerKind.ARCHIVE_ONLY,
        retention_days=30,
        description_vi="Ghi nhận khởi tạo tài khoản PAPER ban đầu",
    ),
    OutboxConsumerOwnership(
        event_type="paper.order_intent.accepted",
        consumer_name=ARCHIVE_CONSUMER_NAME,
        kind=OutboxConsumerKind.ARCHIVE_ONLY,
        retention_days=30,
        description_vi="Lưu trữ sự kiện chấp nhận intent PAPER",
    ),
    OutboxConsumerOwnership(
        event_type="paper.order_intent.cancelled",
        consumer_name=ARCHIVE_CONSUMER_NAME,
        kind=OutboxConsumerKind.ARCHIVE_ONLY,
        retention_days=30,
        description_vi="Lưu trữ sự kiện hủy intent PAPER",
    ),
    OutboxConsumerOwnership(
        event_type="paper.order_intent.expired",
        consumer_name=ARCHIVE_CONSUMER_NAME,
        kind=OutboxConsumerKind.ARCHIVE_ONLY,
        retention_days=30,
        description_vi="Lưu trữ sự kiện hết hạn intent PAPER",
    ),
    OutboxConsumerOwnership(
        event_type="paper.order_intent.unknown",
        consumer_name=ARCHIVE_CONSUMER_NAME,
        kind=OutboxConsumerKind.ARCHIVE_ONLY,
        retention_days=30,
        description_vi="Lưu trữ sự kiện chuyển trạng thái UNKNOWN của intent PAPER",
    ),
    OutboxConsumerOwnership(
        event_type="paper.fill.recorded",
        consumer_name=ARCHIVE_CONSUMER_NAME,
        kind=OutboxConsumerKind.ARCHIVE_ONLY,
        retention_days=30,
        description_vi="Lưu trữ sự kiện khớp lệnh PAPER",
    ),
    OutboxConsumerOwnership(
        event_type="paper.trade.opened",
        consumer_name=ARCHIVE_CONSUMER_NAME,
        kind=OutboxConsumerKind.ARCHIVE_ONLY,
        retention_days=30,
        description_vi="Lưu trữ sự kiện mở giao dịch PAPER",
    ),
    OutboxConsumerOwnership(
        event_type="paper.trade.closed",
        consumer_name=ARCHIVE_CONSUMER_NAME,
        kind=OutboxConsumerKind.ARCHIVE_ONLY,
        retention_days=30,
        description_vi="Lưu trữ sự kiện đóng giao dịch PAPER",
    ),
    OutboxConsumerOwnership(
        event_type="paper.trade_cost.recorded",
        consumer_name=ARCHIVE_CONSUMER_NAME,
        kind=OutboxConsumerKind.ARCHIVE_ONLY,
        retention_days=30,
        description_vi="Lưu trữ sự kiện chi phí/funding giao dịch PAPER",
    ),
    OutboxConsumerOwnership(
        event_type="ops.circuit_breaker.tripped",
        consumer_name=ARCHIVE_CONSUMER_NAME,
        kind=OutboxConsumerKind.ARCHIVE_ONLY,
        retention_days=90,
        description_vi="Lưu trữ sự kiện kích hoạt cầu dao vận hành",
    ),
    OutboxConsumerOwnership(
        event_type="ops.circuit_breaker.resumed",
        consumer_name=ARCHIVE_CONSUMER_NAME,
        kind=OutboxConsumerKind.ARCHIVE_ONLY,
        retention_days=90,
        description_vi="Lưu trữ sự kiện khôi phục cầu dao vận hành",
    ),
    OutboxConsumerOwnership(
        event_type="learning.incident.entry_hold.confirmed",
        consumer_name=ARCHIVE_CONSUMER_NAME,
        kind=OutboxConsumerKind.ARCHIVE_ONLY,
        retention_days=90,
        description_vi="Lưu trữ sự kiện xác nhận khóa vào lệnh do sự cố học máy",
    ),
    OutboxConsumerOwnership(
        event_type="learning.incident.entry_hold.released",
        consumer_name=ARCHIVE_CONSUMER_NAME,
        kind=OutboxConsumerKind.ARCHIVE_ONLY,
        retention_days=90,
        description_vi="Lưu trữ sự kiện mở khóa vào lệnh sau sự cố học máy",
    ),
    OutboxConsumerOwnership(
        event_type="account.foreign_activity.detected",
        consumer_name=ARCHIVE_CONSUMER_NAME,
        kind=OutboxConsumerKind.ARCHIVE_ONLY,
        retention_days=90,
        description_vi="Lưu trữ sự kiện phát hiện thao tác lạ ngoài hệ thống",
    ),
)

_ALERT_OWNERSHIPS: tuple[OutboxConsumerOwnership, ...] = tuple(
    OutboxConsumerOwnership(
        event_type=ev,
        consumer_name="operational-alert-outbox",
        kind=OutboxConsumerKind.ALERT_DISPATCHER,
        retention_days=90,
        description_vi="Điều phối thông báo vận hành cho Owner",
    )
    for ev in OPERATIONAL_ALERT_EVENT_TYPES
    if ev
    not in {
        *{item.event_type for item in _BUSINESS_OWNERSHIPS},
        *{item.event_type for item in _ARCHIVE_ONLY_OWNERSHIPS},
    }
)

OUTBOX_CONSUMER_REGISTRY: tuple[OutboxConsumerOwnership, ...] = (
    _BUSINESS_OWNERSHIPS + _ARCHIVE_ONLY_OWNERSHIPS + _ALERT_OWNERSHIPS
)
OUTBOX_CONSUMER_MAP: dict[str, OutboxConsumerOwnership] = {
    item.event_type: item for item in OUTBOX_CONSUMER_REGISTRY
}
ARCHIVE_ONLY_EVENT_TYPES: tuple[str, ...] = tuple(
    item.event_type
    for item in OUTBOX_CONSUMER_REGISTRY
    if item.kind is OutboxConsumerKind.ARCHIVE_ONLY
)
ALL_REGISTERED_OUTBOX_EVENT_TYPES: tuple[str, ...] = tuple(
    item.event_type for item in OUTBOX_CONSUMER_REGISTRY
)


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
class OutboxPruneResult:
    """Kết quả dọn dẹp sự kiện đã DELIVERED quá hạn retention mà không làm mất tham chiếu."""

    deleted_count: int
    cutoff: datetime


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


async def prune_delivered_outbox_events(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    retention_days: int = DEFAULT_OUTBOX_RETENTION_DAYS,
    now: datetime | None = None,
    limit: int = 500,
) -> OutboxPruneResult:
    """Xóa các sự kiện ``DELIVERED`` quá hạn retention khi không còn bảng nào tham chiếu tới."""
    if retention_days < 1 or limit < 1:
        raise ValueError("retention_days và limit phải lớn hơn 0.")
    current = now if now is not None else datetime.now(UTC)
    cutoff = current - timedelta(days=retention_days)

    manifest_ref = select(OwnerNotificationRecipientManifest.id).where(
        OwnerNotificationRecipientManifest.workspace_id == OutboxEvent.workspace_id,
        OwnerNotificationRecipientManifest.outbox_event_id == OutboxEvent.id,
    )
    delivery_ref = select(OwnerNotificationDelivery.id).where(
        OwnerNotificationDelivery.workspace_id == OutboxEvent.workspace_id,
        OwnerNotificationDelivery.outbox_event_id == OutboxEvent.id,
    )
    eligibility_ref = select(DatasetManifestEligibilityEventRecord.id).where(
        DatasetManifestEligibilityEventRecord.workspace_id == OutboxEvent.workspace_id,
        DatasetManifestEligibilityEventRecord.outbox_event_id == OutboxEvent.id,
    )
    non_archive_receipt_ref = select(ConsumerReceipt.id).where(
        ConsumerReceipt.workspace_id == OutboxEvent.workspace_id,
        ConsumerReceipt.outbox_event_id == OutboxEvent.id,
        ConsumerReceipt.consumer_name != ARCHIVE_CONSUMER_NAME,
    )

    candidate_ids = (
        await session.scalars(
            select(OutboxEvent.id)
            .where(
                OutboxEvent.workspace_id == workspace_id,
                OutboxEvent.status == "DELIVERED",
                OutboxEvent.completed_at.is_not(None),
                OutboxEvent.completed_at < cutoff,
                ~manifest_ref.exists(),
                ~delivery_ref.exists(),
                ~eligibility_ref.exists(),
                ~non_archive_receipt_ref.exists(),
            )
            .order_by(OutboxEvent.completed_at)
            .limit(limit)
        )
    ).all()
    if not candidate_ids:
        return OutboxPruneResult(deleted_count=0, cutoff=cutoff)

    result = await session.execute(
        delete(OutboxEvent).where(
            OutboxEvent.workspace_id == workspace_id,
            OutboxEvent.id.in_(candidate_ids),
        )
    )
    return OutboxPruneResult(deleted_count=int(getattr(result, "rowcount", 0) or 0), cutoff=cutoff)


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
            OutboxEvent.event_type.in_(ALL_REGISTERED_OUTBOX_EVENT_TYPES),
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
