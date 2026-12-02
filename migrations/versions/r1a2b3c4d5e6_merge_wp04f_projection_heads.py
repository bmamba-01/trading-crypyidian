"""Gộp hai nhánh projection WP-04F sau khi hợp nhất CRY-491/492 với WP-04F."""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "r1a2b3c4d5e6"
down_revision: str | Sequence[str] | None = ("o1b2c3d4e5f6", "q0e1f2a3b4c5")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Đánh dấu đã hội tụ hai nhánh migration độc lập, không thay đổi schema."""


def downgrade() -> None:
    """Tách lại hai nhánh migration mà không thay đổi schema."""
