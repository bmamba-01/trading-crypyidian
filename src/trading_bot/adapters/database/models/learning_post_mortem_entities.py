"""ORM model cho bảng lưu bền vững nhãn rà soát hậu kiểm (AI-5 / CRY-236)."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import ForeignKey, Index, String, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from trading_bot.adapters.database.models.base import Base, CreatedAt, UuidPrimaryKey


class LearningPostMortemLabelRecord(Base, UuidPrimaryKey, CreatedAt):
    """Bản ghi nhãn rà soát hậu kiểm giao dịch lưu bền vững trong PostgreSQL."""

    __tablename__ = "learning_post_mortem_label"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "trade_id",
            name="uq_learning_post_mortem_label_workspace_trade",
        ),
        Index("ix_learning_post_mortem_label_workspace_created", "workspace_id", "created_at"),
    )

    workspace_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("workspace.id", ondelete="CASCADE"),
        nullable=False,
    )
    trade_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    bot_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    original_signal: Mapped[str] = mapped_column(String(16), nullable=False)
    counterfactual_action: Mapped[str] = mapped_column(String(32), nullable=False)
    penalty_weight: Mapped[str | None] = mapped_column(String(32), nullable=True)
    deviation_reason: Mapped[str] = mapped_column(Text, nullable=False)
    feature_snapshot_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    ingested_by: Mapped[str] = mapped_column(String(160), nullable=False)
    canonical_hash: Mapped[str] = mapped_column(String(64), nullable=False)
