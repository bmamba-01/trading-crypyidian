"""Truy vấn lịch sử notification theo Owner và workspace hiện tại (WP-04F)."""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, case, func, literal, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select
from sqlalchemy.sql.elements import ColumnElement

from trading_bot.adapters.database.models.entities import OutboxEvent
from trading_bot.application.operational_alert_outbox import (
    _EVENT_TITLES_VI,
    APPROVAL_HISTORY_ONLY_EVENT_TYPES,
    OPERATIONAL_ALERT_EVENT_TYPES,
    sanitize_alert_text,
)

_APPROVAL_EVENT_TYPES = tuple(
    event_type for event_type in OPERATIONAL_ALERT_EVENT_TYPES if event_type.startswith("approval.")
)
_CONFIGURATION_EVENT_TYPES = (
    "settings.published",
    "settings.rolled_back",
    "risk.capacity_breach_after_tightening",
    "risk_appetite.published",
)
_STRATEGY_EVENT_TYPES = (
    "strategy_release.published",
    "strategy_release.retired",
    "watchlist.version_created",
)
_NON_RUNTIME_EVENT_TYPES = frozenset(
    (*_APPROVAL_EVENT_TYPES, *_CONFIGURATION_EVENT_TYPES, *_STRATEGY_EVENT_TYPES)
)
_CATEGORY_EVENT_TYPES: dict[str, tuple[str, ...]] = {
    "approval": _APPROVAL_EVENT_TYPES,
    "configuration": _CONFIGURATION_EVENT_TYPES,
    "strategy": _STRATEGY_EVENT_TYPES,
    "runtime": tuple(
        event_type
        for event_type in OPERATIONAL_ALERT_EVENT_TYPES
        if event_type not in _NON_RUNTIME_EVENT_TYPES
    ),
}
_EVENT_CATEGORY = {
    event_type: category
    for category, event_types in _CATEGORY_EVENT_TYPES.items()
    for event_type in event_types
}
_DELIVERY_STATUS_VALUES = frozenset(
    {"PENDING", "PROCESSING", "SENT", "DEAD", "CANCELLED", "NOT_SENT", "NOT_TARGETED"}
)


def encode_notification_cursor(created_at: datetime, event_id: UUID) -> str:
    """Mã hóa mốc phân trang không chứa workspace hay thông tin nhận Telegram."""
    document = json.dumps(
        {"created_at": created_at.isoformat(), "event_id": str(event_id)},
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(document).decode("ascii").rstrip("=")


def _decode_notification_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        if not cursor or len(cursor) > 512:
            raise ValueError
        padded = cursor + "=" * (-len(cursor) % 4)
        document = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        created_at = datetime.fromisoformat(document["created_at"])
        event_id = UUID(document["event_id"])
        if created_at.tzinfo is None:
            raise ValueError
        return created_at, event_id
    except (ValueError, TypeError, KeyError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("Cursor phân trang notification không hợp lệ") from error


def _notification_statement(*, workspace_id: UUID, membership_id: UUID) -> Select[Any]:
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
        .table_valued("delivery_state", "delivery_attempts", "delivery_completed_at")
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
        )
        .select_from(OutboxEvent)
        .join(event, literal(True))
        .outerjoin(delivery, literal(True))
        .where(
            OutboxEvent.workspace_id == workspace_id,
            OutboxEvent.event_type.in_(OPERATIONAL_ALERT_EVENT_TYPES),
        )
    )


def _effective_delivery_status_expression(
    delivery_state: ColumnElement[str],
) -> ColumnElement[str]:
    return case(
        (OutboxEvent.event_type.in_(tuple(APPROVAL_HISTORY_ONLY_EVENT_TYPES)), literal("NOT_SENT")),
        (delivery_state.is_(None), literal("NOT_TARGETED")),
        else_=delivery_state,
    )


def _row_value(row: Mapping[str, Any] | object, field: str) -> Any:
    if isinstance(row, Mapping):
        return row.get(field)
    return getattr(row, field)


def _safe_payload_text(payload: object, key: str, *, limit: int) -> str | None:
    if not isinstance(payload, dict):
        return None
    value = payload.get(key)
    if not isinstance(value, str):
        return None
    cleaned = sanitize_alert_text(value)[:limit]
    return cleaned or None


def serialize_owner_notification(row: Mapping[str, Any] | object) -> dict[str, object]:
    """Trả đúng field hiển thị; không đưa raw payload hay thông tin Owner khác ra API."""
    event_type = str(_row_value(row, "event_type"))
    payload = _row_value(row, "payload")
    delivery_state = _row_value(row, "delivery_state")
    if event_type in APPROVAL_HISTORY_ONLY_EVENT_TYPES:
        delivery_status = "NOT_SENT"
    elif delivery_state is None:
        delivery_status = "NOT_TARGETED"
    else:
        delivery_status = str(delivery_state)

    event_id = _row_value(row, "event_id")
    aggregate_id = _row_value(row, "aggregate_id")
    occurred_at = _row_value(row, "occurred_at")
    created_at = _row_value(row, "created_at")
    completed_at = _row_value(row, "delivery_completed_at")
    attempts = _row_value(row, "delivery_attempts")
    return {
        "event_id": str(event_id),
        "event_type": event_type,
        "category": _EVENT_CATEGORY.get(event_type, "runtime"),
        "title_vi": _EVENT_TITLES_VI.get(event_type, "Thông báo vận hành"),
        "aggregate_type": str(_row_value(row, "aggregate_type")),
        "aggregate_id": str(aggregate_id),
        "occurred_at": occurred_at.isoformat() if isinstance(occurred_at, datetime) else None,
        "created_at": created_at.isoformat() if isinstance(created_at, datetime) else None,
        "reason": _safe_payload_text(payload, "reason", limit=500),
        "action": _safe_payload_text(payload, "action", limit=80),
        "status": _safe_payload_text(payload, "status", limit=40),
        "environment": _safe_payload_text(payload, "environment", limit=40),
        "subject_type": _safe_payload_text(payload, "subject_type", limit=80),
        "delivery_status": delivery_status,
        "delivery_attempts": int(attempts) if attempts is not None else None,
        "delivery_completed_at": completed_at.isoformat()
        if isinstance(completed_at, datetime)
        else None,
    }


async def list_owner_notifications(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    membership_id: UUID,
    cursor: str | None = None,
    limit: int = 20,
    category: str | None = None,
    delivery_status: str | None = None,
) -> dict[str, object]:
    """Liệt kê notification cùng workspace, với trạng thái của Owner hiện tại."""
    if not 1 <= limit <= 100:
        raise ValueError("Số notification mỗi trang phải từ 1 đến 100")
    statement = _notification_statement(workspace_id=workspace_id, membership_id=membership_id)
    if category is not None:
        category_key = category.lower()
        event_types = _CATEGORY_EVENT_TYPES.get(category_key)
        if event_types is None:
            raise ValueError("Nhóm notification không hợp lệ")
        statement = statement.where(OutboxEvent.event_type.in_(event_types))
    if delivery_status is not None:
        status_key = delivery_status.upper()
        if status_key not in _DELIVERY_STATUS_VALUES:
            raise ValueError("Trạng thái delivery không hợp lệ")
        statement = statement.where(
            _effective_delivery_status_expression(literal_column("owner_delivery.delivery_state"))
            == status_key
        )
    if cursor is not None:
        created_at, event_id = _decode_notification_cursor(cursor)
        statement = statement.where(
            or_(
                OutboxEvent.created_at < created_at,
                and_(OutboxEvent.created_at == created_at, OutboxEvent.id < event_id),
            )
        )
    statement = statement.order_by(OutboxEvent.created_at.desc(), OutboxEvent.id.desc()).limit(
        limit + 1
    )
    rows = (await session.execute(statement)).mappings().all()
    has_more = len(rows) > limit
    page_rows = rows[:limit]
    items = [serialize_owner_notification(row) for row in page_rows]
    next_cursor = None
    if has_more and page_rows:
        last_row = page_rows[-1]
        next_cursor = encode_notification_cursor(
            _row_value(last_row, "created_at"), _row_value(last_row, "event_id")
        )
    return {"items": items, "next_cursor": next_cursor}


async def get_owner_notification(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    membership_id: UUID,
    event_id: UUID,
) -> dict[str, object] | None:
    """Lấy một event trong workspace; delivery join chỉ khớp membership hiện tại."""
    statement = _notification_statement(workspace_id=workspace_id, membership_id=membership_id)
    statement = statement.where(OutboxEvent.id == event_id)
    row = (await session.execute(statement)).mappings().first()
    return serialize_owner_notification(row) if row is not None else None
