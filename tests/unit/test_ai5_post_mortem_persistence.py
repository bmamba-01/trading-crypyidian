"""Unit tests cho lưu bền vững nhãn hậu kiểm (AI-5 / CRY-236)."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from trading_bot.adapters.database.repositories.learning_post_mortem import (
    LearningPostMortemRepository,
    _compute_label_hash,
)
from trading_bot.application.learning_post_mortem import (
    LearningPostMortemService,
    RetrainingSampleRecord,
)


def test_compute_label_hash_deterministic() -> None:
    ws = uuid4()
    sample = RetrainingSampleRecord(
        sample_id=uuid4(),
        trade_id=uuid4(),
        bot_id=uuid4(),
        symbol="BTCUSDT",
        original_signal="LONG",
        counterfactual_action="ABSTAIN",
        penalty_weight="2.0",
        deviation_reason="Vào lệnh ngược xu hướng.",
        feature_snapshot_id="snap-1",
        created_at=datetime.now(UTC),
        ingested_by="owner@crypidian.local",
    )
    assert _compute_label_hash(sample, ws) == _compute_label_hash(sample, ws)
    assert len(_compute_label_hash(sample, ws)) == 64


@pytest.mark.asyncio
async def test_persist_trade_for_ai_retraining_calls_repository_upsert() -> None:
    ws = uuid4()
    trade_id = uuid4()
    bot_id = uuid4()
    session = MagicMock()
    session.scalar = AsyncMock(return_value=None)
    session.add = MagicMock()
    session.flush = AsyncMock()

    service = LearningPostMortemService()
    persisted = await service.persist_trade_for_ai_retraining(
        session=session,
        workspace_id=ws,
        trade_dict={
            "trade_id": str(trade_id),
            "bot_id": str(bot_id),
            "symbol": "ETHUSDT",
            "side": "SHORT",
            "gross_pnl": "-50",
            "net_pnl": "-55",
            "exit_reason": "STOP_LOSS",
        },
        override_reason="Đánh dấu hậu kiểm AI-5",
        ingested_by="owner@crypidian.local",
    )

    assert persisted.trade_id == trade_id
    assert persisted.bot_id == bot_id
    assert persisted.symbol == "ETHUSDT"
    assert persisted.deviation_reason == "Đánh dấu hậu kiểm AI-5"
    assert session.add.call_count == 1
    assert session.flush.await_count == 1
    assert service.get_sample_by_trade_id(trade_id) is not None


@pytest.mark.asyncio
async def test_repository_upsert_updates_existing_record() -> None:
    ws = uuid4()
    existing = MagicMock()
    existing.id = uuid4()
    existing.trade_id = uuid4()
    existing.bot_id = uuid4()
    existing.symbol = "BTCUSDT"
    existing.original_signal = "LONG"
    existing.counterfactual_action = "ABSTAIN"
    existing.penalty_weight = "2.0"
    existing.deviation_reason = "Cũ"
    existing.feature_snapshot_id = None
    existing.created_at = datetime.now(UTC)
    existing.ingested_by = "alice"

    session = MagicMock()
    session.scalar = AsyncMock(return_value=existing)
    session.add = MagicMock()
    session.flush = AsyncMock()

    repo = LearningPostMortemRepository(session)
    sample = RetrainingSampleRecord(
        sample_id=uuid4(),
        trade_id=existing.trade_id,
        bot_id=existing.bot_id,
        symbol="BTCUSDT",
        original_signal="LONG",
        counterfactual_action="REVIEW_REQUIRED",
        penalty_weight=None,
        deviation_reason="Lý do mới",
        feature_snapshot_id="snap-2",
        created_at=datetime.now(UTC),
        ingested_by="bob",
    )
    updated = await repo.upsert_label(workspace_id=ws, sample=sample)

    assert session.add.call_count == 0
    assert session.flush.await_count == 1
    assert updated.deviation_reason == "Lý do mới"
    assert updated.ingested_by == "bob"
    assert updated.feature_snapshot_id == "snap-2"
