"""Repository lưu bền vững nhãn rà soát hậu kiểm giao dịch (AI-5 / CRY-236)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from trading_bot.adapters.database.models.learning_post_mortem_entities import (
    LearningPostMortemLabelRecord,
)
from trading_bot.application.learning_post_mortem import RetrainingSampleRecord


def _compute_label_hash(sample: RetrainingSampleRecord, workspace_id: UUID) -> str:
    payload = {
        "workspace_id": str(workspace_id),
        "trade_id": str(sample.trade_id),
        "bot_id": str(sample.bot_id),
        "symbol": sample.symbol,
        "original_signal": sample.original_signal,
        "counterfactual_action": sample.counterfactual_action,
        "penalty_weight": sample.penalty_weight,
        "deviation_reason": sample.deviation_reason,
        "feature_snapshot_id": sample.feature_snapshot_id,
        "ingested_by": sample.ingested_by,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _to_domain(row: LearningPostMortemLabelRecord) -> RetrainingSampleRecord:
    return RetrainingSampleRecord(
        sample_id=row.id,
        trade_id=row.trade_id,
        bot_id=row.bot_id,
        symbol=row.symbol,
        original_signal=row.original_signal,
        counterfactual_action=row.counterfactual_action,
        penalty_weight=row.penalty_weight,
        deviation_reason=row.deviation_reason,
        feature_snapshot_id=row.feature_snapshot_id,
        created_at=row.created_at,
        ingested_by=row.ingested_by,
    )


class LearningPostMortemRepository:
    """Lưu và truy vấn nhãn rà soát hậu kiểm theo ``workspace_id`` và ``trade_id``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def upsert_label(
        self,
        *,
        workspace_id: UUID,
        sample: RetrainingSampleRecord,
    ) -> RetrainingSampleRecord:
        """Lưu mới hoặc cập nhật nhãn hậu kiểm theo ``(workspace_id, trade_id)``."""
        canonical_hash = _compute_label_hash(sample, workspace_id)
        existing = await self._session.scalar(
            select(LearningPostMortemLabelRecord).where(
                LearningPostMortemLabelRecord.workspace_id == workspace_id,
                LearningPostMortemLabelRecord.trade_id == sample.trade_id,
            )
        )
        if existing is not None:
            existing.bot_id = sample.bot_id
            existing.symbol = sample.symbol
            existing.original_signal = sample.original_signal
            existing.counterfactual_action = sample.counterfactual_action
            existing.penalty_weight = sample.penalty_weight
            existing.deviation_reason = sample.deviation_reason
            existing.feature_snapshot_id = sample.feature_snapshot_id
            existing.ingested_by = sample.ingested_by
            existing.canonical_hash = canonical_hash
            await self._session.flush()
            return _to_domain(existing)

        record = LearningPostMortemLabelRecord(
            id=sample.sample_id,
            workspace_id=workspace_id,
            trade_id=sample.trade_id,
            bot_id=sample.bot_id,
            symbol=sample.symbol,
            original_signal=sample.original_signal,
            counterfactual_action=sample.counterfactual_action,
            penalty_weight=sample.penalty_weight,
            deviation_reason=sample.deviation_reason,
            feature_snapshot_id=sample.feature_snapshot_id,
            ingested_by=sample.ingested_by,
            canonical_hash=canonical_hash,
            created_at=sample.created_at,
        )
        self._session.add(record)
        await self._session.flush()
        return _to_domain(record)

    async def get_by_trade_id(
        self,
        *,
        workspace_id: UUID,
        trade_id: UUID,
    ) -> RetrainingSampleRecord | None:
        row = await self._session.scalar(
            select(LearningPostMortemLabelRecord).where(
                LearningPostMortemLabelRecord.workspace_id == workspace_id,
                LearningPostMortemLabelRecord.trade_id == trade_id,
            )
        )
        return _to_domain(row) if row is not None else None

    async def list_labels(
        self,
        *,
        workspace_id: UUID,
        limit: int = 100,
    ) -> list[RetrainingSampleRecord]:
        rows: Sequence[LearningPostMortemLabelRecord] = (
            await self._session.scalars(
                select(LearningPostMortemLabelRecord)
                .where(LearningPostMortemLabelRecord.workspace_id == workspace_id)
                .order_by(LearningPostMortemLabelRecord.created_at.desc())
                .limit(limit)
            )
        ).all()
        return [_to_domain(row) for row in rows]
