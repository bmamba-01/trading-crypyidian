"""Unit tests cho CRY-489 (WP-04F/Review2): Đóng legacy sender bypass khỏi Owner delivery."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from trading_bot.application.operational_alert_outbox import (
    OperationalAlertDispatchSummary,
    OperationalAlertOutboxConsumer,
)
from trading_bot.application.owner_telegram_delivery import OwnerDeliverySummary


class _StubSender:
    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        message_thread_id: int | None = None,
    ) -> dict[str, object]:
        del chat_id, text, message_thread_id
        return {"ok": True}


class _DummySessionMaker:
    def __call__(self) -> object:
        raise AssertionError("Legacy direct DB query path must not be called")


@pytest.mark.asyncio
async def test_process_once_and_process_owner_deliveries_reject_cross_workspace() -> None:
    ws_a = uuid4()
    ws_b = uuid4()
    consumer = OperationalAlertOutboxConsumer(
        _DummySessionMaker(),  # type: ignore[arg-type]
        sender=_StubSender(),  # type: ignore[arg-type]
        workspace_id=ws_a,
        now_provider=lambda: datetime(2026, 12, 2, 13, 0, tzinfo=UTC),
    )

    with pytest.raises(ValueError, match="workspace_id"):
        await consumer.process_once(workspace_id=ws_b)

    with pytest.raises(ValueError, match="workspace_id"):
        await consumer.process_owner_deliveries_once(workspace_id=ws_b)


@pytest.mark.asyncio
async def test_tick_and_process_once_delegate_to_owner_delivery_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_a = uuid4()
    consumer = OperationalAlertOutboxConsumer(
        _DummySessionMaker(),  # type: ignore[arg-type]
        sender=_StubSender(),  # type: ignore[arg-type]
        workspace_id=ws_a,
    )
    owner_summary = OwnerDeliverySummary(
        manifests_created=1,
        deliveries_enqueued=2,
        claimed=2,
        sent=1,
        cancelled=1,
        retried=0,
        dead_lettered=0,
    )
    mock_owner = AsyncMock(return_value=owner_summary)
    monkeypatch.setattr(consumer, "process_owner_deliveries_once", mock_owner)

    tick_res = await consumer.tick()
    assert tick_res == OperationalAlertDispatchSummary(
        claimed=2,
        delivered=1,
        skipped_duplicate=0,
        retried=0,
        dead_lettered=0,
    )
    once_res = await consumer.process_once(workspace_id=ws_a, limit=15)
    assert once_res == tick_res
    assert mock_owner.await_count == 2
    assert mock_owner.await_args_list[0].kwargs["workspace_id"] == ws_a
    assert mock_owner.await_args_list[1].kwargs["workspace_id"] == ws_a
    assert mock_owner.await_args_list[1].kwargs["limit"] == 15
