"""Unit tests cho WP-04F Task 2 (CRY-480): Fan-out & retry delivery at-least-once theo Owner."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from trading_bot.adapters.database.models import OutboxEvent
from trading_bot.application.operational_alert_outbox import (
    OperationalAlertOutboxConsumer,
    format_operational_alert_vi,
)
from trading_bot.application.owner_telegram_delivery import (
    TELEGRAM_DEFINITIVE_REJECTION,
    TELEGRAM_OUTCOME_UNKNOWN,
    TELEGRAM_TRANSIENT_ERROR,
    AmbiguousTelegramDeliveryError,
    DefinitiveTelegramRejectionError,
    OwnerDeliverySummary,
    classify_telegram_delivery_error,
    compute_retry_delay,
)


def test_classify_telegram_delivery_errors_distinguishes_rejection_timeout_and_transient() -> None:
    """Phân biệt rõ từ chối vĩnh viễn, timeout/crash mơ hồ và lỗi mạng tạm thời."""
    rej = classify_telegram_delivery_error(DefinitiveTelegramRejectionError("403 bot blocked"))
    assert rej.error_code == TELEGRAM_DEFINITIVE_REJECTION
    assert rej.retryable is False

    for ambiguous_exc in (
        TimeoutError("read timed out"),
        ConnectionResetError("peer reset"),
        AmbiguousTelegramDeliveryError("accepted then crashed before ack"),
    ):
        amb = classify_telegram_delivery_error(ambiguous_exc)
        assert amb.error_code == TELEGRAM_OUTCOME_UNKNOWN
        assert amb.retryable is True

    transient = classify_telegram_delivery_error(ConnectionError("temporary DNS error"))
    assert transient.error_code == TELEGRAM_TRANSIENT_ERROR
    assert transient.retryable is True


def test_compute_retry_delay_exponential_and_bounded() -> None:
    """Exponential backoff phải tăng dần và bị chặn trên bởi max_delay_seconds."""
    assert compute_retry_delay(1, base_delay_seconds=5, max_delay_seconds=30) == timedelta(
        seconds=5
    )
    assert compute_retry_delay(2, base_delay_seconds=5, max_delay_seconds=30) == timedelta(
        seconds=10
    )
    assert compute_retry_delay(3, base_delay_seconds=5, max_delay_seconds=30) == timedelta(
        seconds=20
    )
    assert compute_retry_delay(4, base_delay_seconds=5, max_delay_seconds=30) == timedelta(
        seconds=30
    )
    assert compute_retry_delay(10, base_delay_seconds=5, max_delay_seconds=30) == timedelta(
        seconds=30
    )


def test_operational_alert_message_contains_stable_event_reference_and_redacts_secrets() -> None:
    """Tin nhắn cảnh báo luôn chứa Mã sự kiện ổn định để dedupe at-least-once và che bí mật."""
    event_id = uuid4()
    ev = OutboxEvent(
        id=event_id,
        workspace_id=uuid4(),
        event_type="ops.circuit_breaker.tripped",
        aggregate_type="workspace",
        aggregate_id=uuid4(),
        occurred_at=datetime.now(UTC),
        correlation_id=uuid4(),
        idempotency_key="ik-480-ref",
        schema_version=1,
        payload={"reason": "Ngắt do bot_token=123456:ABCDEFGHIJKLMNOPQRSTUV"},
        status="PENDING",
        attempts=0,
    )
    msg = format_operational_alert_vi(
        ev,
        mode="PAPER",
        workspace_label="Crypidian WS",
        admin_base_url="https://admin.local",
    )
    assert f"Mã sự kiện: {event_id}" in msg.text_vi
    assert "123456:ABCDEFGHIJKLMNOPQRSTUV" not in msg.text_vi
    assert "[ĐÃ ẨN BÍ MẬT]" in msg.text_vi


def test_owner_delivery_uses_only_configured_https_notification_detail_link() -> None:
    """Owner Telegram nhận deep link lịch sử chỉ từ origin HTTPS đã cho phép."""
    event_id = uuid4()
    ev = OutboxEvent(
        id=event_id,
        workspace_id=uuid4(),
        event_type="bot.paused",
        aggregate_type="bot",
        aggregate_id=uuid4(),
        occurred_at=datetime.now(UTC),
        correlation_id=uuid4(),
        idempotency_key="ik-owner-notification-url",
        schema_version=1,
        payload={"reason": "Tạm dừng"},
        status="PENDING",
        attempts=0,
    )

    safe = format_operational_alert_vi(
        ev,
        mode="PAPER",
        workspace_label="Crypidian WS",
        admin_base_url="https://admin.example.test",
        owner_notification_link=True,
        allowed_hosts=("admin.example.test",),
    )
    unsafe = format_operational_alert_vi(
        ev,
        mode="PAPER",
        workspace_label="Crypidian WS",
        admin_base_url="http://admin.example.test",
        owner_notification_link=True,
        allowed_hosts=("admin.example.test",),
    )

    assert safe.admin_link == f"https://admin.example.test/admin/notifications/{event_id}"
    assert safe.admin_link in safe.text_vi
    assert unsafe.admin_link == ""
    assert "Xem trên Admin Web:" not in unsafe.text_vi


@pytest.mark.asyncio
async def test_background_tick_uses_workspace_scoped_owner_delivery_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Worker chạy nền phải dùng fan-out Owner, không chạy đường legacy của CRY-274."""
    workspace_id = uuid4()
    consumer = OperationalAlertOutboxConsumer(
        object(),  # type: ignore[arg-type]
        sender=object(),  # type: ignore[arg-type]
        workspace_id=workspace_id,
    )
    expected = OwnerDeliverySummary(0, 0, 0, 0, 0, 0, 0)
    called: list[dict[str, object]] = []

    async def owner_pipeline(**kwargs: object) -> OwnerDeliverySummary:
        called.append(kwargs)
        return expected

    async def legacy_pipeline(**_kwargs: object) -> None:
        pytest.fail("Worker không được gọi process_once legacy")

    monkeypatch.setattr(consumer, "process_owner_deliveries_once", owner_pipeline)
    monkeypatch.setattr(consumer, "process_once", legacy_pipeline)

    result = await consumer.tick()

    assert result is expected
    assert called == [{"workspace_id": workspace_id}]
