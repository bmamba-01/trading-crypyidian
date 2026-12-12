"""Cấp SELECT cho macro_calendar_fetch/market_liquidation và tối ưu InitPlan RLS.

Revision ID: 3b8d5f2a9c14
Revises: 2a9c4e7f1b03
Create Date: 2026-12-12 14:52:00.000000
"""

from __future__ import annotations

from alembic import op

revision = "3b8d5f2a9c14"
down_revision = "2a9c4e7f1b03"
branch_labels = None
depends_on = None

_REPORT_READER = "crypidian_admin_report_reader"

_NEW_WORKSPACE_TABLES = (
    "macro_calendar_fetch",
    "market_liquidation",
)

_EXISTING_WORKSPACE_TABLES = (
    "ingestion_gap",
    "market_instrument",
    "market_live_quote",
    "market_mark_price",
)

_WORKSPACE_PAGE_TABLES = (
    "analyst_run",
    "run_report",
)

_BOT_SCOPED_TABLES = (
    "bot_decision",
    "bot_runtime_state",
    "fill",
    "order_intent",
    "paper_account_seed",
    "position_event",
    "proposal_backtest",
    "risk_reservation",
    "trade",
    "trade_cost",
    "trade_plan",
)

_WS_INITPLAN = "(SELECT NULLIF(current_setting('app.workspace_id', true), '')::uuid)"


def _recreate_policy(table: str, predicate: str) -> None:
    policy = f"wp06_admin_report_reader_{table}_select"
    op.execute(f"DROP POLICY IF EXISTS {policy} ON public.{table}")
    op.execute(
        f"CREATE POLICY {policy} ON public.{table} "
        f"FOR SELECT TO {_REPORT_READER} USING ({predicate})"
    )


def upgrade() -> None:
    for table in _NEW_WORKSPACE_TABLES:
        op.execute(f"GRANT SELECT ON public.{table} TO {_REPORT_READER}")
        op.execute(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
        _recreate_policy(
            table,
            f"workspace_id = {_WS_INITPLAN} AND "
            f"(SELECT public.wp06_admin_report_reader_can_read_workspace({_WS_INITPLAN}))",
        )

    for table in _EXISTING_WORKSPACE_TABLES:
        _recreate_policy(
            table,
            f"workspace_id = {_WS_INITPLAN} AND "
            f"(SELECT public.wp06_admin_report_reader_can_read_workspace({_WS_INITPLAN}))",
        )

    for table in _WORKSPACE_PAGE_TABLES:
        _recreate_policy(
            table,
            f"workspace_id = {_WS_INITPLAN} AND "
            f"(SELECT public.wp06_admin_report_reader_can_read_workspace_page({_WS_INITPLAN}))",
        )

    for table in _BOT_SCOPED_TABLES:
        _recreate_policy(
            table,
            f"workspace_id = {_WS_INITPLAN} AND "
            f"public.wp06_admin_report_reader_can_access(workspace_id, bot_id)",
        )


def downgrade() -> None:
    for table in _BOT_SCOPED_TABLES:
        _recreate_policy(table, "public.wp06_admin_report_reader_can_access(workspace_id, bot_id)")

    for table in _WORKSPACE_PAGE_TABLES:
        _recreate_policy(
            table, "public.wp06_admin_report_reader_can_read_workspace_page(workspace_id)"
        )

    for table in _EXISTING_WORKSPACE_TABLES:
        _recreate_policy(table, "public.wp06_admin_report_reader_can_read_workspace(workspace_id)")

    for table in _NEW_WORKSPACE_TABLES:
        policy = f"wp06_admin_report_reader_{table}_select"
        op.execute(f"DROP POLICY IF EXISTS {policy} ON public.{table}")
        op.execute(f"REVOKE SELECT ON public.{table} FROM {_REPORT_READER}")
