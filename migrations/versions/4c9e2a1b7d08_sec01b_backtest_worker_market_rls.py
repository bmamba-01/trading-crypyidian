"""SEC-01b: bổ sung crypidian_backtest_worker vào policy workspace_isolation của bảng market.

Migration o8c9d0e1f2a3 thu hẹp policy `workspace_isolation` trên các bảng market
về `crypidian_trading_runtime`, `crypidian_trainer_worker`, `crypidian_ingestion_worker`,
bỏ sót `crypidian_backtest_worker` dù worker đã có grant SELECT trên `market_bar`,
`market_instrument` (f7a9c1e3d5b7) và `market_funding` (d8f1b3a5c7e9).

Revision ID: 4c9e2a1b7d08
Revises: 3b8d5f2a9c14
Create Date: 2026-12-14 11:00:00.000000
"""

from __future__ import annotations

from alembic import op

revision = "4c9e2a1b7d08"
down_revision = "3b8d5f2a9c14"
branch_labels = None
depends_on = None

BACKTEST_MARKET_TABLES: tuple[str, ...] = (
    "market_bar",
    "market_instrument",
    "market_funding",
)
OLD_MARKET_POLICY_ROLES = (
    "crypidian_trading_runtime, crypidian_trainer_worker, crypidian_ingestion_worker"
)
NEW_MARKET_POLICY_ROLES = (
    "crypidian_trading_runtime, crypidian_trainer_worker, "
    "crypidian_ingestion_worker, crypidian_backtest_worker"
)


def upgrade() -> None:
    """Bổ sung crypidian_backtest_worker vào policy workspace_isolation giữ nguyên predicate."""
    for table in BACKTEST_MARKET_TABLES:
        op.execute(
            f'ALTER POLICY workspace_isolation ON public."{table}" TO {NEW_MARKET_POLICY_ROLES}'
        )


def downgrade() -> None:
    """Khôi phục danh sách role của policy workspace_isolation như o8c9d0e1f2a3."""
    for table in BACKTEST_MARKET_TABLES:
        op.execute(
            f'ALTER POLICY workspace_isolation ON public."{table}" TO {OLD_MARKET_POLICY_ROLES}'
        )
