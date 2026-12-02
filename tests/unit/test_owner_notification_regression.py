"""Hồi quy contract chung của notification Owner workspace-scoped."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from trading_bot.application.operational_alert_outbox import (
    APPROVAL_HISTORY_ONLY_EVENT_TYPES,
    OPERATIONAL_ALERT_EVENT_TYPES,
    TELEGRAM_PUSH_EVENT_TYPES,
    _validate_telegram_push_event_types,
)
from trading_bot.application.owner_notifications import (
    _CATEGORY_EVENT_TYPES,
    serialize_owner_notification,
)


def test_every_notification_event_has_one_history_category_and_push_is_explicit() -> None:
    categorized = [event_type for values in _CATEGORY_EVENT_TYPES.values() for event_type in values]

    assert len(categorized) == len(set(categorized))
    assert set(categorized) == set(OPERATIONAL_ALERT_EVENT_TYPES)
    assert set(TELEGRAM_PUSH_EVENT_TYPES) == (
        set(OPERATIONAL_ALERT_EVENT_TYPES) - set(APPROVAL_HISTORY_ONLY_EVENT_TYPES)
    )
    assert APPROVAL_HISTORY_ONLY_EVENT_TYPES == {"approval.cancelled", "approval.expired"}
    with pytest.raises(ValueError, match="không nằm trong allowlist Telegram push"):
        _validate_telegram_push_event_types(("approval.cancelled",))


def test_serializer_exposes_only_current_owner_safe_fields_for_push_and_history_only() -> None:
    now = datetime(2026, 12, 2, 8, 0, tzinfo=UTC)
    allowed = {
        "event_id",
        "event_type",
        "category",
        "title_vi",
        "aggregate_type",
        "aggregate_id",
        "occurred_at",
        "created_at",
        "reason",
        "action",
        "status",
        "environment",
        "subject_type",
        "delivery_status",
        "delivery_attempts",
        "delivery_completed_at",
    }

    def row(event_type: str, delivery_state: str | None) -> SimpleNamespace:
        return SimpleNamespace(
            event_id=uuid4(),
            event_type=event_type,
            aggregate_type="approval_request",
            aggregate_id=uuid4(),
            occurred_at=now,
            created_at=now,
            payload={
                "reason": "Duyệt với api_key=NEVER_RENDER_THIS",
                "action": "settings.publish",
                "status": "APPROVED",
                "environment": "PAPER",
                "subject_type": "workspace_settings_version",
                "raw_diff": {"secret": "HIDDEN_DIFF"},
                "telegram_chat_id": "99887766",
                "telegram_user_id": "88776655",
                "other_owner_email": "other-owner@example.test",
            },
            delivery_state=delivery_state,
            delivery_attempts=1 if delivery_state else None,
            delivery_completed_at=now if delivery_state else None,
        )

    pushed = serialize_owner_notification(row("approval.approved", "SENT"))
    history_only = serialize_owner_notification(row("approval.expired", None))

    assert set(pushed) == set(history_only) == allowed
    assert pushed["delivery_status"] == "SENT"
    assert history_only["delivery_status"] == "NOT_SENT"
    assert "[ĐÃ ẨN BÍ MẬT]" in str(pushed["reason"])
    rendered = str(pushed) + str(history_only)
    for forbidden in (
        "NEVER_RENDER_THIS",
        "HIDDEN_DIFF",
        "99887766",
        "88776655",
        "other-owner@example.test",
        "raw_diff",
    ):
        assert forbidden not in rendered
