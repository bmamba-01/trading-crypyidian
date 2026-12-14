"""CK-8 (CRY-226): tạo bảng chart_drawing với RLS theo workspace + thành viên.

Revision ID: c8e9a0b1d2f3
Revises: 7a2b4c6d8e0f
Create Date: 2026-12-14 17:40:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c8e9a0b1d2f3"
down_revision: str | None = "7a2b4c6d8e0f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ADMIN_WEB = "crypidian_admin_web"
_MEMBER_PREDICATE = (
    "workspace_id = NULLIF(pg_catalog.current_setting('app.workspace_id', true), '')::uuid "
    "AND membership_id = "
    "NULLIF(pg_catalog.current_setting('app.actor_membership_id', true), '')::uuid"
)


def upgrade() -> None:
    """Tạo bảng chart_drawing, bật FORCE RLS và cấp quyền cho crypidian_admin_web."""
    op.create_table(
        "chart_drawing",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("membership_id", sa.Uuid(), nullable=False),
        sa.Column("symbol", sa.String(length=40), nullable=False),
        sa.Column(
            "drawings",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "jsonb_typeof(drawings) = 'array'",
            name=op.f("ck_chart_drawing_chart_drawing_array"),
        ),
        sa.CheckConstraint(
            "jsonb_array_length(drawings) <= 200",
            name=op.f("ck_chart_drawing_chart_drawing_max_items"),
        ),
        sa.ForeignKeyConstraint(
            ["membership_id"],
            ["user_membership.id"],
            name=op.f("fk_chart_drawing_membership_id_user_membership"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name=op.f("fk_chart_drawing_workspace_id_workspace"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_chart_drawing")),
        sa.UniqueConstraint(
            "workspace_id",
            "membership_id",
            "symbol",
            name="uq_chart_drawing_scope_symbol",
        ),
    )
    op.execute("ALTER TABLE public.chart_drawing ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.chart_drawing FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY member_isolation
        ON public.chart_drawing
        TO {ADMIN_WEB}
        USING ({_MEMBER_PREDICATE})
        WITH CHECK ({_MEMBER_PREDICATE})
        """
    )
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.chart_drawing TO {ADMIN_WEB}")


def downgrade() -> None:
    """Thu hồi quyền, tắt RLS và xóa bảng chart_drawing."""
    op.execute(
        f"REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLE public.chart_drawing FROM {ADMIN_WEB}"
    )
    op.execute("DROP POLICY IF EXISTS member_isolation ON public.chart_drawing")
    op.execute("ALTER TABLE public.chart_drawing NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.chart_drawing DISABLE ROW LEVEL SECURITY")
    op.drop_table("chart_drawing")
