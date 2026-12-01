"""Unit tests cho WP-04F Task 2 (CRY-480): Fan-out & retry delivery at-least-once theo Owner."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from trading_bot.adapters.database.models import OutboxEvent
from trading_bot.application.operational_alert_outbox import format_operational_alert_vi
from trading_bot.application.owner_telegram_delivery import (
    TELEGRAM_DEFINITIVE_REJECTION,
    TELEGRAM_OUTCOME_UNKNOWN,
    TELEGRAM_TRANSIENT_ERROR,
    AmbiguousTelegramDeliveryError,
    DefinitiveTelegramRejectionError,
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
