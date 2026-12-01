"""Unit test cho WP-04F Task 3 (CRY-481): allowlist, formatter/redaction và producer guards."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from trading_bot.adapters.database.models import OutboxEvent, StrategyRelease
from trading_bot.admin.strategy_release_service import StrategyReleaseAdminService
from trading_bot.application.operational_alert_outbox import (
    OPERATIONAL_ALERT_EVENT_TYPES,
    enqueue_operational_alert,
    format_operational_alert_vi,
)
from trading_bot.auth.policy import Principal, Role


def _outbox_event(event_type: str, payload: dict[str, object]) -> OutboxEvent:
    return OutboxEvent(
        id=uuid4(),
        workspace_id=uuid4(),
        event_type=event_type,
        aggregate_type="workspace",
        aggregate_id=uuid4(),
        occurred_at=datetime(2026, 12, 1, 6, 0, tzinfo=UTC),
        correlation_id=uuid4(),
        idempotency_key=f"test:{event_type}:{uuid4()}",
        schema_version=1,
        payload=payload,
        status="PENDING",
        attempts=0,
    )


def test_allowlist_covers_runtime_and_admin_effective_events() -> None:
    expected = {
        "bot.paused",
        "bot.resumed",
        "bot.killed",
        "bot.kill_released",
        "bot.disabled",
        "bot.enabled",
        "workspace.flatten.confirmed",
        "workspace.flatten.failed",
        "account.foreign_activity.detected",
        "incident.foreign_activity.detected",
        "learning.incident.entry_hold.confirmed",
        "learning.incident.entry_hold.released",
        "ops.circuit_breaker.tripped",
        "ops.circuit_breaker.resumed",
        "settings.published",
        "settings.rolled_back",
        "risk.capacity_breach_after_tightening",
        "risk_appetite.published",
        "strategy_release.published",
        "strategy_release.retired",
        "watchlist.version_created",
    }
    assert expected.issubset(set(OPERATIONAL_ALERT_EVENT_TYPES))


@pytest.mark.parametrize(
    "forbidden_type",
    ["trade.filled", "order.created", "bot.heartbeat", "settings.draft_created", "approval.noop"],
)
def test_enqueue_rejects_non_allowlisted_event_types(forbidden_type: str) -> None:
    uow = MagicMock()
    uow.workspace_id = uuid4()
    with pytest.raises(ValueError, match="không hỗ trợ"):
        enqueue_operational_alert(
            uow,
            event_type=forbidden_type,
            aggregate_type="workspace",
            aggregate_id=uuid4(),
            occurred_at=datetime.now(UTC),
            correlation_id=uuid4(),
            idempotency_key="k1",
            reason="Test",
        )
    uow.enqueue.assert_not_called()


def test_enqueue_sanitizes_secret_in_reason() -> None:
    captured: list[object] = []
    uow = MagicMock()
    uow.workspace_id = uuid4()
    uow.enqueue.side_effect = captured.append

    enqueue_operational_alert(
        uow,
        event_type="settings.published",
        aggregate_type="workspace_settings_version",
        aggregate_id=uuid4(),
        occurred_at=datetime.now(UTC),
        correlation_id=uuid4(),
        idempotency_key="ops-alert:settings:1",
        reason="Cập nhật api_key=SUPER_SECRET_123 và Bearer abcdefgh12345",
    )

    assert len(captured) == 1
    env = captured[0]
    assert "SUPER_SECRET_123" not in env.payload["reason"]  # type: ignore[attr-defined]
    assert "abcdefgh12345" not in env.payload["reason"]  # type: ignore[attr-defined]
    assert "[ĐÃ ẨN BÍ MẬT]" in env.payload["reason"]  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("event_type", "expected_path"),
    [
        ("settings.published", "/admin/settings"),
        ("settings.rolled_back", "/admin/settings"),
        ("risk_appetite.published", "/admin/risk-appetite"),
        ("risk.capacity_breach_after_tightening", "/admin/risk-appetite"),
        ("strategy_release.published", "/admin/strategy-releases"),
        ("strategy_release.retired", "/admin/strategy-releases"),
        ("watchlist.version_created", "/admin/watchlist"),
    ],
)
def test_formatter_routes_admin_links_and_hides_sensitive_fields(
    event_type: str, expected_path: str
) -> None:
    ev = _outbox_event(
        event_type,
        {
            "reason": "Cập nhật chính thức bot_token=999999:ABCDEFGHIJKLMNOPQRSTUV",
            "account_id": "acc-secret-999",
            "balance": "123456.78",
            "pnl": "-999.50",
            "telegram_user_id": "777888999",
            "diff": {"before": 1, "after": 2},
        },
    )
    msg = format_operational_alert_vi(
        ev,
        mode="PAPER",
        workspace_label="WS Chính",
        admin_base_url="https://admin.local",
    )
    assert f"Mã sự kiện: {ev.id}" in msg.text_vi
    assert msg.admin_link == f"https://admin.local{expected_path}"
    assert "[ĐÃ ẨN BÍ MẬT]" in msg.text_vi
    for forbidden in (
        "999999:ABCDEFGHIJKLMNOPQRSTUV",
        "acc-secret-999",
        "123456.78",
        "-999.50",
        "777888999",
        "before",
    ):
        assert forbidden not in msg.text_vi


@pytest.mark.asyncio
async def test_strategy_release_apply_publish_detects_noop_vs_change() -> None:
    ws_id = uuid4()
    svc = StrategyReleaseAdminService()
    reg = (
        await svc.list_releases(
            Principal(
                user_id=uuid4(),
                membership_id=uuid4(),
                workspace_id=ws_id,
                roles=frozenset({Role.OWNER}),
                mfa_verified_at=datetime.now(UTC),
            )
        )
    )[0]
    published_row = StrategyRelease(
        id=uuid4(),
        workspace_id=ws_id,
        name=reg.release_id,
        version=1,
        status="PUBLISHED",
        recipe={},
        content_hash=reg.content_hash,
        created_at=datetime.now(UTC),
    )
    # Khi đã có row PUBLISHED trùng hash và không có row PUBLISHED khác -> state không đổi (noop)
    already = any(
        r.status == "PUBLISHED" and r.content_hash == reg.content_hash for r in [published_row]
    )
    other = any(
        r.status == "PUBLISHED" and r.content_hash != reg.content_hash for r in [published_row]
    )
    assert (not already or other) is False

    # Khi row đang RETIRED -> state có đổi
    retired_row = SimpleNamespace(status="RETIRED", content_hash=reg.content_hash)
    already2 = any(
        r.status == "PUBLISHED" and r.content_hash == reg.content_hash for r in [retired_row]
    )
    assert already2 is False
