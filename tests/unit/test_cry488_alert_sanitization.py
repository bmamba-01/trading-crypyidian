"""Unit tests cho CRY-488 (WP-04F/Review1): Chặn URL phishing và ghi đè payload notification."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

from trading_bot.application.operational_alert_outbox import (
    enqueue_operational_alert,
    format_operational_alert_vi,
    sanitize_alert_text,
)


class _RecordingUow:
    def __init__(self, workspace_id: UUID) -> None:
        self.workspace_id = workspace_id
        self.enqueued: list[object] = []

    def enqueue(self, envelope: object) -> None:
        self.enqueued.append(envelope)


def test_sanitize_alert_text_masks_external_urls_and_secrets() -> None:
    raw = (
        "Xem https://evil.example/login hoặc http://phish.test?a=1 và "
        "www.evil.example/verify; bot_token=123456:ABCDEFGHIJKLMNOPQRSTUVWX "
        "password=mysecret"
    )
    cleaned = sanitize_alert_text(raw)
    assert "evil.example" not in cleaned
    assert "phish.test" not in cleaned
    assert "123456:ABCDEFGHIJKLMNOPQRSTUVWX" not in cleaned
    assert "mysecret" not in cleaned
    assert "[ĐÃ ẨN URL]" in cleaned
    assert "[ĐÃ ẨN BÍ MẬT]" in cleaned


def test_enqueue_operational_alert_blocks_envelope_override_and_sanitizes_recursively() -> None:
    ws_id = uuid4()
    other_ws = uuid4()
    release_id = uuid4()
    uow = _RecordingUow(ws_id)

    enqueue_operational_alert(
        uow,  # type: ignore[arg-type]
        event_type="strategy_release.published",
        aggregate_type="strategy_release",
        aggregate_id=release_id,
        occurred_at=datetime(2026, 12, 2, 12, 0, tzinfo=UTC),
        correlation_id=uuid4(),
        idempotency_key="cry488-test-1",
        reason="Phát hành tại https://evil.example/steal",
        reason_code="STRATEGY_PUBLISH",
        extra_payload={
            "workspace_id": str(other_ws),
            "reason": "Ghi đè lý do giả mạo",
            "reason_code": "FAKE_CODE",
            "chat_id": 999888,
            "bot_token": "123456:ABCDEFGHIJKLMNOPQRSTUVWX",
            "raw_diff": {"secret": "password=abc"},
            "release_id": release_id,
            "version": 3,
            "risk_profile_changed": True,
            "nested": {
                "note": "Kiểm tra www.evil.example/a",
                "password": "hidden",
                "items": ["https://bad.example/x", 42],
            },
        },
    )

    assert len(uow.enqueued) == 1
    payload = uow.enqueued[0].payload  # type: ignore[attr-defined]
    # Envelope fields cannot be overridden
    assert payload["workspace_id"] == str(ws_id)
    assert payload["reason_code"] == "STRATEGY_PUBLISH"
    assert "Ghi đè lý do giả mạo" not in payload["reason"]
    assert "evil.example" not in payload["reason"]
    assert "[ĐÃ ẨN URL]" in payload["reason"]

    # Sensitive keys dropped
    assert "chat_id" not in payload
    assert "bot_token" not in payload
    assert "raw_diff" not in payload
    assert "password" not in payload["nested"]

    # Structured valid fields preserved and nested strings sanitized
    assert payload["release_id"] == str(release_id)
    assert payload["version"] == 3
    assert payload["risk_profile_changed"] is True
    assert "evil.example" not in payload["nested"]["note"]
    assert "[ĐÃ ẨN URL]" in payload["nested"]["note"]
    assert "bad.example" not in payload["nested"]["items"][0]
    assert "[ĐÃ ẨN URL]" in payload["nested"]["items"][0]
    assert payload["nested"]["items"][1] == 42


def test_format_operational_alert_vi_keeps_internal_deep_link_and_masks_reason_url() -> None:
    from trading_bot.adapters.database.models import OutboxEvent

    ev = OutboxEvent(
        id=uuid4(),
        workspace_id=uuid4(),
        event_type="approval.requested",
        aggregate_type="approval_request",
        aggregate_id=uuid4(),
        occurred_at=datetime(2026, 12, 2, 12, 0, tzinfo=UTC),
        created_at=datetime(2026, 12, 2, 12, 0, tzinfo=UTC),
        correlation_id=uuid4(),
        idempotency_key="cry488-fmt-1",
        schema_version=1,
        payload={
            "mode": "PAPER",
            "reason": "Mở https://evil.example/phish để duyệt",
        },
        status="PENDING",
        attempts=0,
    )
    msg = format_operational_alert_vi(
        ev,
        mode="PAPER",
        workspace_label="WS Test",
        admin_base_url="https://admin.crypidian.vn",
    )
    assert "evil.example" not in msg.text_vi
    assert "[ĐÃ ẨN URL]" in msg.text_vi
    assert f"https://admin.crypidian.vn/admin/notifications/{ev.id}" in msg.text_vi
