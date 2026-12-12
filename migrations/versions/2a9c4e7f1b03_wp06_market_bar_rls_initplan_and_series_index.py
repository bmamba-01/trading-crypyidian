"""Tối ưu RLS InitPlan và partial index cho truy vấn series trên market_bar.

Revision ID: 2a9c4e7f1b03
Revises: 162d9cad5812
Create Date: 2026-12-12 14:45:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "2a9c4e7f1b03"
down_revision = "162d9cad5812"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_market_bar_closed_series",
        "market_bar",
        ["workspace_id", "symbol", "timeframe", "source", "available_at"],
        unique=False,
        postgresql_where=sa.text("is_closed IS TRUE"),
    )
    op.execute(
        "DROP POLICY IF EXISTS wp06_admin_report_reader_market_bar_select ON public.market_bar"
    )
    op.execute(
        """
        CREATE POLICY wp06_admin_report_reader_market_bar_select
        ON public.market_bar
        FOR SELECT
        TO crypidian_admin_report_reader
        USING (
            workspace_id = (SELECT NULLIF(current_setting('app.workspace_id', true), '')::uuid)
            AND (
                SELECT public.wp06_admin_report_reader_can_read_workspace(
                    NULLIF(current_setting('app.workspace_id', true), '')::uuid
                )
            )
        )
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP POLICY IF EXISTS wp06_admin_report_reader_market_bar_select ON public.market_bar"
    )
    op.execute(
        """
        CREATE POLICY wp06_admin_report_reader_market_bar_select
        ON public.market_bar
        FOR SELECT
        TO crypidian_admin_report_reader
        USING (public.wp06_admin_report_reader_can_read_workspace(workspace_id))
        """
    )
    op.drop_index("ix_market_bar_closed_series", table_name="market_bar")
