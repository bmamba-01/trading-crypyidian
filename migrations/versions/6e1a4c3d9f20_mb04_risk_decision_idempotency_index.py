"""MB-04/deferred: thêm expression index cho payload->>'idempotency_key' trên risk_decision.

Revision ID: 6e1a4c3d9f20
Revises: 5d0f3b2c8e19
Create Date: 2026-12-14 14:00:00.000000
"""

from __future__ import annotations

from alembic import op

revision = "6e1a4c3d9f20"
down_revision = "5d0f3b2c8e19"
branch_labels = None
depends_on = None

INDEX_NAME = "ix_risk_decision_idempotency_key"


def upgrade() -> None:
    """Tạo partial expression index phục vụ get_decision_by_idempotency_key."""
    op.execute(
        f"""
        CREATE INDEX IF NOT EXISTS {INDEX_NAME}
        ON public.risk_decision (
            workspace_id,
            account_id,
            bot_id,
            (payload ->> 'idempotency_key')
        )
        WHERE payload ? 'idempotency_key'
        """
    )


def downgrade() -> None:
    """Xóa expression index khi rollback migration."""
    op.execute(f"DROP INDEX IF EXISTS public.{INDEX_NAME}")
