"""Kiểm tra phân loại push/history-only cho event approval SEC-21."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from trading_bot.application import operational_alert_outbox
from trading_bot.application.operational_alert_outbox import (
    APPROVAL_HISTORY_ONLY_EVENT_TYPES,
    OPERATIONAL_ALERT_EVENT_TYPES,
    TELEGRAM_PUSH_EVENT_TYPES,
    enqueue_operational_alert,
)


class _OutboxCapture:
    def __init__(self) -> None:
        self.workspace_id = uuid4()
        self.events = []

    def enqueue(self, event: object) -> None:
        self.events.append(event)


def test_approval_lifecycle_event_recording_and_telegram_push_policy() -> None:
    push_events = {
        "approval.requested",
        "approval.approved",
        "approval.rejected",
        "approval.stale",
        "approval.consumed",
    }
    history_only_events = set(APPROVAL_HISTORY_ONLY_EVENT_TYPES)
    telegram_push_events = set(TELEGRAM_PUSH_EVENT_TYPES)

    assert push_events | history_only_events <= set(OPERATIONAL_ALERT_EVENT_TYPES)
    assert push_events <= telegram_push_events
    assert history_only_events.isdisjoint(telegram_push_events)

    uow = _OutboxCapture()
    approval_id = uuid4()
    for revision, event_type in enumerate(sorted(push_events | history_only_events), start=1):
        enqueue_operational_alert(
            uow,  # type: ignore[arg-type]
            event_type=event_type,
            aggregate_type="approval_request",
            aggregate_id=approval_id,
            occurred_at=datetime(2026, 12, 1, tzinfo=UTC),
            correlation_id=uuid4(),
            idempotency_key=f"owner-approval:{approval_id}:{revision}",
            reason="Thay đổi trạng thái approval",
            extra_payload={
                "approval_id": str(approval_id),
                "status": event_type.removeprefix("approval."),
                "subject_type": "workspace_settings_version",
            },
        )

    assert len(uow.events) == 7
    assert {event.event_type for event in uow.events} == push_events | history_only_events
    for event in uow.events:
        assert event.aggregate_type == "approval_request"
        assert event.aggregate_id == approval_id
        assert event.payload["approval_id"] == str(approval_id)
        assert "payload_hash" not in event.payload
        assert "diff" not in event.payload


def test_telegram_push_allowlist_cannot_be_overridden_with_history_only_events() -> None:
    """Caller không được ép worker gửi cancelled/expired bằng event_types tùy chỉnh."""
    import pytest

    with pytest.raises(ValueError, match="allowlist Telegram push"):
        operational_alert_outbox._validate_telegram_push_event_types(
            ["approval.requested", "approval.cancelled"]
        )
