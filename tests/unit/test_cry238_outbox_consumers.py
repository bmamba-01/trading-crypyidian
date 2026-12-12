"""Kiểm thử đơn vị CRY-238: registry, archiver, retention và health lag."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from trading_bot.adapters.database.repositories.live_monitor import CONSUMED_OUTBOX_EVENT_TYPES
from trading_bot.application.operational_alert_outbox import OPERATIONAL_ALERT_EVENT_TYPES
from trading_bot.application.outbox_consumers import (
    ALL_REGISTERED_OUTBOX_EVENT_TYPES,
    ARCHIVE_CONSUMER_NAME,
    ARCHIVE_ONLY_EVENT_TYPES,
    OUTBOX_CONSUMER_REGISTRY,
    OutboxArchiverService,
    OutboxConsumerKind,
    classify_outbox_event_type,
    load_outbox_health_snapshot,
)
from trading_bot.observability.security_alerts import SecurityAlertType

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


def test_outbox_registry_covers_all_produced_types() -> None:
    """Mọi event_type nghiệp vụ, cảnh báo và paper.* đều có chủ sở hữu rõ ràng."""
    for ev in OPERATIONAL_ALERT_EVENT_TYPES:
        assert classify_outbox_event_type(ev) is not None
    for ev in (
        "signal.evidence.recorded.v1",
        "research.rights_changed.v1",
        "paper.account.seeded",
        "paper.order_intent.accepted",
        "paper.order_intent.cancelled",
        "paper.order_intent.expired",
        "paper.order_intent.unknown",
        "paper.fill.recorded",
        "paper.trade.opened",
        "paper.trade.closed",
        "paper.trade_cost.recorded",
        "paper.exit_fill.recorded",
        "paper.position.transition",
        "bot.created",
        "bot.config.draft_created",
        "bot.config.draft_updated",
        "bot.config.published",
        "bot.config.rolled_back",
        "member.role_updated",
        "ops.circuit_breaker.tripped",
        "ops.circuit_breaker.resumed",
        "learning.incident.entry_hold.confirmed",
        "learning.incident.entry_hold.released",
        "account.foreign_activity.detected",
        *(item.value for item in SecurityAlertType),
    ):
        owner = classify_outbox_event_type(ev)
        assert owner is not None
    paper_owner = classify_outbox_event_type("paper.fill.recorded")
    assert paper_owner is not None
    assert paper_owner.kind is OutboxConsumerKind.ARCHIVE_ONLY
    assert set(ARCHIVE_ONLY_EVENT_TYPES).issubset(set(ALL_REGISTERED_OUTBOX_EVENT_TYPES))
    assert "paper.order_intent.accepted" in CONSUMED_OUTBOX_EVENT_TYPES
    assert "signal.evidence.recorded.v1" in CONSUMED_OUTBOX_EVENT_TYPES
    assert all(item.retention == "retain_indefinitely" for item in OUTBOX_CONSUMER_REGISTRY)
    assert classify_outbox_event_type("future.unreviewed.event.v9") is None


@pytest.mark.asyncio
async def test_outbox_archiver_acknowledges_archive_events_and_fails_unknown() -> None:
    """Archiver xác nhận event ARCHIVE_ONLY qua ConsumerReceipt và record_failure event lạ."""
    ws_id = uuid4()
    ev_paper = SimpleNamespace(id=uuid4(), event_type="paper.order_intent.accepted")
    ev_unknown = SimpleNamespace(id=uuid4(), event_type="unknown.unregistered.event")

    repo = MagicMock()
    repo.claim_ready = AsyncMock(return_value=[ev_paper, ev_unknown])
    repo.acknowledge = AsyncMock(return_value=True)
    repo.record_failure = AsyncMock(return_value="PENDING")

    archiver = OutboxArchiverService()
    with patch("trading_bot.application.outbox_consumers.OutboxRepository", return_value=repo):
        res = await archiver.process_once(
            MagicMock(), workspace_id=ws_id, worker_id="archiver-1", now=NOW
        )

    assert res.claimed_count == 2
    assert res.acknowledged_count == 1
    assert res.receipts_created == 1
    assert res.failed_count == 1
    repo.acknowledge.assert_awaited_once_with(
        workspace_id=ws_id,
        event_id=ev_paper.id,
        worker_id="archiver-1",
        consumer_name=ARCHIVE_CONSUMER_NAME,
        now=NOW,
    )
    repo.record_failure.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_load_outbox_health_snapshot_computes_counts_and_lag() -> None:
    """load_outbox_health_snapshot trả đúng PENDING/DEAD, attempts và lag giây."""
    ws_id = uuid4()
    session = MagicMock()
    session.scalar = AsyncMock(
        side_effect=[
            4,
            1,
            5,
            NOW - timedelta(seconds=45),
        ]
    )
    snap = await load_outbox_health_snapshot(session, workspace_id=ws_id, now=NOW)
    assert snap.pending_count == 4
    assert snap.dead_count == 1
    assert snap.max_attempts == 5
    assert snap.oldest_pending_lag_seconds == 45
    oldest_pending_query = str(session.scalar.await_args_list[-1].args[0])
    assert "event_type" not in oldest_pending_query
