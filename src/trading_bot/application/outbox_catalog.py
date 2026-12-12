"""Catalog tường minh ánh xạ event outbox tới consumer và chính sách lưu giữ."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

from trading_bot.application.operational_alert_outbox import OPERATIONAL_ALERT_EVENT_TYPES
from trading_bot.observability.security_alerts import SecurityAlertType

EVIDENCE_EVENT_TYPE = "signal.evidence.recorded.v1"
RIGHTS_EVENT_TYPE = "research.rights_changed.v1"
EVIDENCE_CONSUMER = "bot-evidence-fanout"
RIGHTS_CONSUMER = "wp06.dataset-rights-eligibility.v1"
OPERATIONAL_ALERT_CONSUMER = "telegram_operational_alert_worker"
ARCHIVE_ONLY_OUTBOX_CONSUMER = "outbox_archive_only.v1"
OUTBOX_RETENTION_POLICY = "retain_indefinitely"

PAPER_OUTBOX_EVENT_TYPES = frozenset(
    {
        "paper.account.seeded",
        "paper.order_intent.accepted",
        "paper.order_intent.cancelled",
        "paper.order_intent.expired",
        "paper.order_intent.unknown",
        "paper.fill.recorded",
        "paper.exit_fill.recorded",
        "paper.position.transition",
        "paper.trade.opened",
        "paper.trade.closed",
        "paper.trade_cost.recorded",
    }
)

AUDIT_ONLY_OUTBOX_EVENT_TYPES = frozenset(
    {
        "bot.created",
        "bot.config.draft_created",
        "bot.config.draft_updated",
        "bot.config.published",
        "bot.config.rolled_back",
        "member.role_updated",
    }
)

SECURITY_ALERT_OUTBOX_EVENT_TYPES = frozenset(item.value for item in SecurityAlertType)

OTHER_ARCHIVE_ONLY_EVENT_TYPES = frozenset(
    {
        "ops.circuit_breaker.tripped",
        "ops.circuit_breaker.resumed",
        "learning.incident.entry_hold.confirmed",
        "learning.incident.entry_hold.released",
        "account.foreign_activity.detected",
    }
)


class OutboxEventDisposition(StrEnum):
    """Cách xử lý một loại event đã được xem xét."""

    BUSINESS = "business"
    ARCHIVE_ONLY = "archive_only"


@dataclass(frozen=True, slots=True)
class OutboxEventPolicy:
    """Chủ sở hữu, ý nghĩa xử lý và retention cho một event type."""

    consumer_name: str
    disposition: OutboxEventDisposition
    rationale_vi: str
    retention: str = OUTBOX_RETENTION_POLICY


def _build_catalog() -> Mapping[str, OutboxEventPolicy]:
    catalog: dict[str, OutboxEventPolicy] = {}
    archive_only = (
        PAPER_OUTBOX_EVENT_TYPES
        | AUDIT_ONLY_OUTBOX_EVENT_TYPES
        | SECURITY_ALERT_OUTBOX_EVENT_TYPES
        | OTHER_ARCHIVE_ONLY_EVENT_TYPES
    )
    groups = (
        (
            (EVIDENCE_EVENT_TYPE,),
            OutboxEventPolicy(
                EVIDENCE_CONSUMER,
                OutboxEventDisposition.BUSINESS,
                "Fan-out signal evidence tới quyết định của từng bot.",
            ),
        ),
        (
            (RIGHTS_EVENT_TYPE,),
            OutboxEventPolicy(
                RIGHTS_CONSUMER,
                OutboxEventDisposition.BUSINESS,
                "Vô hiệu hóa eligibility khi quyền dữ liệu thay đổi.",
            ),
        ),
        (
            tuple(
                event_type
                for event_type in OPERATIONAL_ALERT_EVENT_TYPES
                if event_type not in archive_only
            ),
            OutboxEventPolicy(
                OPERATIONAL_ALERT_CONSUMER,
                OutboxEventDisposition.BUSINESS,
                "Gửi hoặc lưu lịch sử cảnh báo theo workspace.",
            ),
        ),
        (
            tuple(sorted(archive_only)),
            OutboxEventPolicy(
                ARCHIVE_ONLY_OUTBOX_CONSUMER,
                OutboxEventDisposition.ARCHIVE_ONLY,
                "Ledger/audit là nguồn nghiệp vụ; receipt chỉ lưu trữ. Nhóm này ưu tiên khi "
                "event cũng xuất hiện trong danh sách cảnh báo để tránh gửi trùng side effect.",
            ),
        ),
    )
    for event_types, policy in groups:
        for event_type in event_types:
            if event_type in catalog:
                raise RuntimeError(f"Outbox event type bị gán nhiều owner: {event_type}")
            catalog[event_type] = policy
    return MappingProxyType(catalog)


OUTBOX_EVENT_CATALOG: Mapping[str, OutboxEventPolicy] = _build_catalog()
ARCHIVE_ONLY_OUTBOX_EVENT_TYPES = frozenset(
    event_type
    for event_type, policy in OUTBOX_EVENT_CATALOG.items()
    if policy.disposition is OutboxEventDisposition.ARCHIVE_ONLY
)
MANAGED_OUTBOX_EVENT_TYPES = tuple(sorted(OUTBOX_EVENT_CATALOG))


def outbox_event_policy(event_type: str) -> OutboxEventPolicy | None:
    """Trả policy đã duyệt; loại mới chưa có trong catalog không tự nhận consumer."""

    return OUTBOX_EVENT_CATALOG.get(event_type)


__all__ = [
    "ARCHIVE_ONLY_OUTBOX_CONSUMER",
    "ARCHIVE_ONLY_OUTBOX_EVENT_TYPES",
    "AUDIT_ONLY_OUTBOX_EVENT_TYPES",
    "EVIDENCE_CONSUMER",
    "EVIDENCE_EVENT_TYPE",
    "MANAGED_OUTBOX_EVENT_TYPES",
    "OPERATIONAL_ALERT_CONSUMER",
    "OTHER_ARCHIVE_ONLY_EVENT_TYPES",
    "OUTBOX_EVENT_CATALOG",
    "OUTBOX_RETENTION_POLICY",
    "PAPER_OUTBOX_EVENT_TYPES",
    "RIGHTS_CONSUMER",
    "RIGHTS_EVENT_TYPE",
    "SECURITY_ALERT_OUTBOX_EVENT_TYPES",
    "OutboxEventDisposition",
    "OutboxEventPolicy",
    "outbox_event_policy",
]
