"""Bảng lưu bản vẽ biểu đồ cá nhân theo workspace và thành viên (CRY-226 / CK-8)."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    PrimaryKeyConstraint,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from trading_bot.adapters.database.models.base import Base


class ChartDrawingRecord(Base):
    """Lưu danh sách hình vẽ của từng thành viên cho mỗi mã giao dịch trên `/admin/chart`."""

    __tablename__ = "chart_drawing"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_chart_drawing"),
        ForeignKeyConstraint(["workspace_id"], ["workspace.id"], ondelete="CASCADE"),
        ForeignKeyConstraint(["membership_id"], ["user_membership.id"], ondelete="CASCADE"),
        UniqueConstraint(
            "workspace_id",
            "membership_id",
            "symbol",
            name="uq_chart_drawing_scope_symbol",
        ),
        CheckConstraint("jsonb_typeof(drawings) = 'array'", name="chart_drawing_array"),
        CheckConstraint("jsonb_array_length(drawings) <= 200", name="chart_drawing_max_items"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    membership_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    symbol: Mapped[str] = mapped_column(String(40), nullable=False)
    drawings: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=sql_text("'[]'::jsonb"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=sql_text("now()"),
    )


__all__ = ["ChartDrawingRecord"]
