"""Dịch vụ đọc lịch sử notification và delivery theo workspace cho Owner (WP-04F / CRY-483)."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Select, and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from trading_bot.adapters.database.models import (
    OutboxEvent,
    OwnerNotificationDelivery,
    Workspace,
)
from trading_bot.application.operational_alert_outbox import (
    HISTORY_ONLY_ALERT_EVENT_TYPES,
    OPERATIONAL_ALERT_EVENT_TYPES,
    format_operational_alert_vi,
)

NOTIFICATION_CATEGORIES: tuple[str, ...] = (
    "runtime",
    "settings",
    "risk",
    "strategy",
    "approval",
    "incident",
)

DELIVERY_STATUSES: frozenset[str] = frozenset(
    {"PENDING", "PROCESSING", "SENT", "DEAD", "CANCELLED"}
)

_ALLOWED_SUMMARY_KEYS: tuple[str, ...] = (
    "action",
    "environment",
    "status",
    "subject_type",
    "subject_id",
    "approval_id",
    "release_id",
    "version",
    "symbol_count",
    "entry_state",
    "kill_state",
    "reason_code",
    "bot_id",
    "operation_id",
    "target_count",
)


@dataclass(frozen=True, slots=True)
class OwnerNotificationItem:
    """Bản ghi notification đã sanitize cho Owner hiện tại; không chứa chat ID hay raw payload."""

    event_id: UUID
    event_type: str
    category: str
    title_vi: str
    mode: str
    reason: str
    admin_link: str
    aggregate_type: str
    aggregate_id: UUID
    occurred_at: datetime
    created_at: datetime
    delivery_mode: str
    delivery_status: str | None
    delivery_attempts: int | None
    delivery_last_error_code: str | None
    delivery_completed_at: datetime | None
    summary_fields: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": str(self.event_id),
            "event_type": self.event_type,
            "category": self.category,
            "title_vi": self.title_vi,
            "mode": self.mode,
            "reason": self.reason,
            "admin_link": self.admin_link,
            "aggregate_type": self.aggregate_type,
            "aggregate_id": str(self.aggregate_id),
            "occurred_at": self.occurred_at.isoformat(),
            "created_at": self.created_at.isoformat(),
            "delivery_mode": self.delivery_mode,
            "delivery_status": self.delivery_status,
            "delivery_attempts": self.delivery_attempts,
            "delivery_last_error_code": self.delivery_last_error_code,
            "delivery_completed_at": (
                self.delivery_completed_at.isoformat() if self.delivery_completed_at else None
            ),
            "summary_fields": dict(self.summary_fields),
        }


@dataclass(frozen=True, slots=True)
class OwnerNotificationPage:
    """Trang kết quả phân trang theo cursor ``(created_at, event_id)``."""

    items: tuple[OwnerNotificationItem, ...]
    next_cursor: str | None


def category_for_event_type(event_type: str) -> str:
    """Ánh xạ ``event_type`` sang nhóm nghiệp vụ phục vụ lọc và hiển thị."""
    if event_type.startswith(("bot.", "workspace.flatten.")):
        return "runtime"
    if event_type.startswith("settings."):
        return "settings"
    if event_type.startswith(("risk_appetite.", "risk.capacity_", "ops.circuit_breaker.")):
        return "risk"
    if event_type.startswith(("strategy_release.", "watchlist.")):
        return "strategy"
    if event_type.startswith("approval."):
        return "approval"
    return "incident"


def _event_types_for_category(category: str | None) -> tuple[str, ...]:
    if category is None or not category.strip():
        return OPERATIONAL_ALERT_EVENT_TYPES
    clean = category.strip().lower()
    if clean not in NOTIFICATION_CATEGORIES:
        raise ValueError(f"Danh mục thông báo không hợp lệ: {category}")
    return tuple(et for et in OPERATIONAL_ALERT_EVENT_TYPES if category_for_event_type(et) == clean)


def _encode_cursor(created_at: datetime, event_id: UUID) -> str:
    utc_dt = created_at.astimezone(UTC) if created_at.tzinfo else created_at.replace(tzinfo=UTC)
    raw = f"{utc_dt.isoformat()}|{event_id}".encode()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        ts_part, id_part = decoded.split("|", 1)
        dt = datetime.fromisoformat(ts_part)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC), UUID(id_part)
    except Exception as exc:  # noqa: BLE001
        raise ValueError("Cursor phân trang không hợp lệ.") from exc


def _extract_summary_fields(raw_payload: object) -> dict[str, Any]:
    """Chỉ giữ các trường allowlist an toàn; tuyệt đối không trả raw JSON hay chat ID."""
    if not isinstance(raw_payload, dict):
        return {}
    result: dict[str, Any] = {}
    for key in _ALLOWED_SUMMARY_KEYS:
        val = raw_payload.get(key)
        if val is not None and isinstance(val, (str, int, bool)):
            result[key] = val
    return result


def _is_postgres_session(session: AsyncSession) -> bool:
    target = getattr(session, "sync_session", session)
    bind = getattr(target, "bind", None)
    if bind is None and callable(getattr(target, "get_bind", None)):
        try:
            bind = target.get_bind()
        except Exception:  # noqa: BLE001
            bind = None
    dialect = getattr(bind, "dialect", None)
    return getattr(dialect, "name", None) == "postgresql"


def _serialize_item(
    event: OutboxEvent,
    delivery: OwnerNotificationDelivery | None,
    *,
    mode: str,
    workspace_label: str,
    admin_base_url: str,
    delivery_projection: Any | None = None,
) -> OwnerNotificationItem:
    formatted = format_operational_alert_vi(
        event,
        mode=mode,
        workspace_label=workspace_label,
        admin_base_url=admin_base_url,
    )
    title_line = formatted.text_vi.splitlines()[0]
    title_vi = title_line.split("] ", 1)[1] if "] " in title_line else event.event_type
    delivery_mode = (
        "HISTORY_ONLY" if event.event_type in HISTORY_ONLY_ALERT_EVENT_TYPES else "TELEGRAM_PUSH"
    )
    if delivery_projection is not None:
        delivery_status = delivery_projection.delivery_status
        delivery_attempts = delivery_projection.delivery_attempts
        delivery_last_error_code = delivery_projection.delivery_last_error_code
        delivery_completed_at = delivery_projection.delivery_completed_at
    elif delivery is not None:
        delivery_status = delivery.state
        delivery_attempts = delivery.attempts
        delivery_last_error_code = delivery.last_error_code
        delivery_completed_at = delivery.completed_at
    else:
        delivery_status = None
        delivery_attempts = None
        delivery_last_error_code = None
        delivery_completed_at = None
    return OwnerNotificationItem(
        event_id=event.id,
        event_type=event.event_type,
        category=category_for_event_type(event.event_type),
        title_vi=title_vi,
        mode=formatted.mode,
        reason=formatted.reason,
        admin_link=formatted.admin_link,
        aggregate_type=event.aggregate_type,
        aggregate_id=event.aggregate_id,
        occurred_at=event.occurred_at,
        created_at=event.created_at,
        delivery_mode=delivery_mode,
        delivery_status=delivery_status,
        delivery_attempts=delivery_attempts,
        delivery_last_error_code=delivery_last_error_code,
        delivery_completed_at=delivery_completed_at,
        summary_fields=_extract_summary_fields(event.payload),
    )


async def _workspace_meta(session: AsyncSession, workspace_id: UUID) -> tuple[str, str]:
    row = (
        await session.execute(
            select(Workspace.name, Workspace.mode).where(Workspace.id == workspace_id)
        )
    ).one_or_none()
    if row is None:
        return str(workspace_id), "PAPER"
    return str(row[0]), str(row[1])


def _base_notification_query(
    *,
    workspace_id: UUID,
    membership_id: UUID,
    allowed_event_types: tuple[str, ...],
) -> Select[Any]:
    del membership_id
    return select(
        OutboxEvent.id,
        OutboxEvent.workspace_id,
        OutboxEvent.event_type,
        OutboxEvent.aggregate_type,
        OutboxEvent.aggregate_id,
        OutboxEvent.occurred_at,
        OutboxEvent.created_at,
        OutboxEvent.payload,
        OutboxEvent.status,
    ).where(
        OutboxEvent.workspace_id == workspace_id,
        OutboxEvent.event_type.in_(allowed_event_types),
    )


def _row_to_event_and_delivery(
    row: Any,
) -> tuple[OutboxEvent, OwnerNotificationDelivery | None]:
    if len(row) == 2:
        return row[0], row[1]
    ev = OutboxEvent(
        id=row[0],
        workspace_id=row[1],
        event_type=row[2],
        aggregate_type=row[3],
        aggregate_id=row[4],
        occurred_at=row[5],
        created_at=row[6],
        payload=row[7],
        status=row[8],
    )
    return ev, row[9] if len(row) > 9 else None


async def _fetch_delivery_projections(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    membership_id: UUID,
    event_ids: list[UUID],
) -> dict[UUID, Any]:
    if not event_ids or not _is_postgres_session(session):
        return {}
    rows = (
        await session.execute(
            text(
                "SELECT outbox_event_id, delivery_status, delivery_attempts, "
                "delivery_last_error_code, delivery_completed_at "
                "FROM public.wp04f_project_owner_deliveries(:ws, :mem, :ids)"
            ),
            {"ws": workspace_id, "mem": membership_id, "ids": event_ids},
        )
    ).all()
    return {row.outbox_event_id: row for row in rows}


async def list_owner_notifications(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    membership_id: UUID,
    cursor: str | None = None,
    limit: int = 20,
    category: str | None = None,
    delivery_status: str | None = None,
    admin_base_url: str = "",
) -> OwnerNotificationPage:
    """Liệt kê thông báo của workspace kèm trạng thái delivery thuộc riêng Owner hiện tại."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit phải nằm trong [1, 100].")

    allowed_types = _event_types_for_category(category)
    clean_status: str | None = None
    if delivery_status is not None and delivery_status.strip():
        clean_status = delivery_status.strip().upper()
        if clean_status not in DELIVERY_STATUSES and clean_status != "HISTORY_ONLY":
            raise ValueError(f"Trạng thái delivery không hợp lệ: {delivery_status}")

    stmt = _base_notification_query(
        workspace_id=workspace_id,
        membership_id=membership_id,
        allowed_event_types=allowed_types,
    )
    if clean_status == "HISTORY_ONLY":
        stmt = stmt.where(OutboxEvent.event_type.in_(tuple(HISTORY_ONLY_ALERT_EVENT_TYPES)))
    elif clean_status is not None and _is_postgres_session(session):
        stmt = stmt.where(
            text(
                "outbox_event.id IN ("
                "SELECT outbox_event_id FROM public.wp04f_project_owner_deliveries("
                ":proj_ws, :proj_mem, NULL) WHERE delivery_status = :proj_status)"
            ).bindparams(proj_ws=workspace_id, proj_mem=membership_id, proj_status=clean_status)
        )

    if cursor is not None and cursor.strip():
        cursor_dt, cursor_id = _decode_cursor(cursor.strip())
        stmt = stmt.where(
            or_(
                OutboxEvent.created_at < cursor_dt,
                and_(OutboxEvent.created_at == cursor_dt, OutboxEvent.id < cursor_id),
            )
        )

    stmt = stmt.order_by(OutboxEvent.created_at.desc(), OutboxEvent.id.desc()).limit(limit + 1)
    rows = (await session.execute(stmt)).all()

    deduped: list[tuple[OutboxEvent, OwnerNotificationDelivery | None]] = []
    seen_event_ids: set[UUID] = set()
    for row in rows:
        event, delivery = _row_to_event_and_delivery(row)
        if event.id in seen_event_ids:
            continue
        seen_event_ids.add(event.id)
        deduped.append((event, delivery))

    has_more = len(deduped) > limit
    page_rows = deduped[:limit]
    workspace_label, mode = await _workspace_meta(session, workspace_id)
    proj_by_id = await _fetch_delivery_projections(
        session,
        workspace_id=workspace_id,
        membership_id=membership_id,
        event_ids=[ev.id for ev, _ in page_rows],
    )
    items = tuple(
        _serialize_item(
            event,
            delivery,
            mode=mode,
            workspace_label=workspace_label,
            admin_base_url=admin_base_url,
            delivery_projection=proj_by_id.get(event.id),
        )
        for event, delivery in page_rows
    )
    next_cursor = (
        _encode_cursor(page_rows[-1][0].created_at, page_rows[-1][0].id) if has_more else None
    )
    return OwnerNotificationPage(items=items, next_cursor=next_cursor)


async def get_owner_notification(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    membership_id: UUID,
    event_id: UUID,
    admin_base_url: str = "",
) -> OwnerNotificationItem | None:
    """Đọc chi tiết 1 notification thuộc workspace & trạng thái delivery của Owner hiện tại."""
    stmt = (
        _base_notification_query(
            workspace_id=workspace_id,
            membership_id=membership_id,
            allowed_event_types=OPERATIONAL_ALERT_EVENT_TYPES,
        )
        .where(OutboxEvent.id == event_id)
        .limit(1)
    )
    row = (await session.execute(stmt)).one_or_none()
    if row is None:
        return None
    event, delivery = _row_to_event_and_delivery(row)
    workspace_label, mode = await _workspace_meta(session, workspace_id)
    proj_by_id = await _fetch_delivery_projections(
        session,
        workspace_id=workspace_id,
        membership_id=membership_id,
        event_ids=[event.id],
    )
    return _serialize_item(
        event,
        delivery,
        mode=mode,
        workspace_label=workspace_label,
        admin_base_url=admin_base_url,
        delivery_projection=proj_by_id.get(event.id),
    )


__all__ = [
    "DELIVERY_STATUSES",
    "NOTIFICATION_CATEGORIES",
    "OwnerNotificationItem",
    "OwnerNotificationPage",
    "category_for_event_type",
    "get_owner_notification",
    "list_owner_notifications",
]
