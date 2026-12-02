"""Dịch vụ đọc lịch sử notification và delivery theo workspace cho Owner (WP-04F / CRY-483)."""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from sqlalchemy import Select, and_, func, literal, literal_column, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from trading_bot.adapters.database.models import (
    OutboxEvent,
    Workspace,
)
from trading_bot.application.operational_alert_outbox import (
    HISTORY_ONLY_ALERT_EVENT_TYPES,
    OPERATIONAL_ALERT_EVENT_TYPES,
    format_operational_alert_vi,
    sanitize_alert_text,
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
_ACTION_IDENTIFIER_PATTERN = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+")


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
            if isinstance(val, str):
                if key == "action" and _ACTION_IDENTIFIER_PATTERN.fullmatch(val):
                    result[key] = val[:160]
                    continue
                cleaned = sanitize_alert_text(val)[:160]
                if cleaned:
                    result[key] = cleaned
            else:
                result[key] = val
    return result


def _serialize_item(
    event: Any,
    delivery: Any | None,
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
    else:
        delivery_status = delivery.state if delivery is not None else None
        delivery_attempts = delivery.attempts if delivery is not None else None
        delivery_last_error_code = delivery.last_error_code if delivery is not None else None
        delivery_completed_at = delivery.completed_at if delivery is not None else None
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


async def _fetch_delivery_projections(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    membership_id: UUID,
    event_ids: list[UUID],
) -> dict[UUID, Any]:
    """Đọc trạng thái delivery qua projection đã khóa theo Owner và workspace."""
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


def _base_notification_query(
    *,
    workspace_id: UUID,
    membership_id: UUID,
    allowed_event_types: tuple[str, ...],
) -> Select[Any]:
    event = (
        func.public.wp04f_owner_notification_event_projection(
            workspace_id, membership_id, OutboxEvent.id
        )
        .table_valued(
            "event_id",
            "event_type",
            "aggregate_type",
            "aggregate_id",
            "occurred_at",
            "created_at",
            "payload",
        )
        .lateral("owner_event")
    )
    delivery = (
        func.public.wp04f_owner_notification_delivery_status(
            workspace_id, membership_id, event.c.event_id
        )
        .table_valued(
            "delivery_state",
            "delivery_attempts",
            "delivery_completed_at",
            "delivery_last_error_code",
        )
        .lateral("owner_delivery")
    )
    return (
        select(
            event.c.event_id,
            event.c.event_type,
            event.c.aggregate_type,
            event.c.aggregate_id,
            event.c.occurred_at,
            event.c.created_at,
            event.c.payload,
            delivery.c.delivery_state,
            delivery.c.delivery_attempts,
            delivery.c.delivery_completed_at,
            delivery.c.delivery_last_error_code,
        )
        .select_from(OutboxEvent)
        .join(event, literal(True))
        .outerjoin(delivery, literal(True))
        .where(
            OutboxEvent.workspace_id == workspace_id,
            OutboxEvent.event_type.in_(allowed_event_types),
        )
    )


def _row_to_event_and_delivery(row: Any) -> tuple[Any, Any | None]:
    """Tạo view-model từ các cột an toàn do hai projection function trả về."""
    event = SimpleNamespace(
        id=row["event_id"],
        workspace_id=None,
        event_type=row["event_type"],
        aggregate_type=row["aggregate_type"],
        aggregate_id=row["aggregate_id"],
        occurred_at=row["occurred_at"],
        created_at=row["created_at"],
        payload=row["payload"],
    )
    delivery_state = row["delivery_state"]
    delivery = (
        SimpleNamespace(
            state=delivery_state,
            attempts=row["delivery_attempts"],
            completed_at=row["delivery_completed_at"],
            last_error_code=row["delivery_last_error_code"],
        )
        if delivery_state is not None
        else None
    )
    return event, delivery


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
    elif clean_status is not None:
        stmt = stmt.where(literal_column("owner_delivery.delivery_state") == clean_status)

    if cursor is not None and cursor.strip():
        cursor_dt, cursor_id = _decode_cursor(cursor.strip())
        stmt = stmt.where(
            or_(
                OutboxEvent.created_at < cursor_dt,
                and_(OutboxEvent.created_at == cursor_dt, OutboxEvent.id < cursor_id),
            )
        )

    stmt = stmt.order_by(OutboxEvent.created_at.desc(), OutboxEvent.id.desc()).limit(limit + 1)
    rows = (await session.execute(stmt)).mappings().all()

    has_more = len(rows) > limit
    page_rows = rows[:limit]
    workspace_label, mode = await _workspace_meta(session, workspace_id)
    delivery_by_id = await _fetch_delivery_projections(
        session,
        workspace_id=workspace_id,
        membership_id=membership_id,
        event_ids=[row["event_id"] for row in page_rows],
    )
    items = tuple(
        _serialize_item(
            event,
            delivery,
            mode=mode,
            workspace_label=workspace_label,
            admin_base_url=admin_base_url,
            delivery_projection=delivery_by_id.get(event.id),
        )
        for event, delivery in (_row_to_event_and_delivery(row) for row in page_rows)
    )
    next_cursor = (
        _encode_cursor(page_rows[-1]["created_at"], page_rows[-1]["event_id"]) if has_more else None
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
        .order_by(OutboxEvent.created_at.desc())
        .limit(1)
    )
    row = (await session.execute(stmt)).mappings().first()
    if row is None:
        return None
    event, delivery = _row_to_event_and_delivery(row)
    workspace_label, mode = await _workspace_meta(session, workspace_id)
    delivery_by_id = await _fetch_delivery_projections(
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
        delivery_projection=delivery_by_id.get(event.id),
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
