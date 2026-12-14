"""WP-07B: bổ sung crypidian_market_signal_worker vào policy workspace_isolation.

Migration o8c9d0e1f2a3 thu hẹp policy `workspace_isolation` trên `market_bar`,
`market_instrument` và `feature_snapshot` nhưng bỏ sót `crypidian_market_signal_worker`
dù worker đã có quyền SELECT/INSERT hợp lệ từ d4f6a8c0e2b1.

Revision ID: 7a2b4c6d8e0f
Revises: c4e6a8b0d2f4
Create Date: 2026-12-14 16:40:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "7a2b4c6d8e0f"
down_revision: str | None = "c4e6a8b0d2f4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_MARKET_BAR_ROLES = (
    "crypidian_trading_runtime, crypidian_trainer_worker, "
    "crypidian_ingestion_worker, crypidian_backtest_worker, crypidian_candidate_builder"
)
NEW_MARKET_BAR_ROLES = f"{OLD_MARKET_BAR_ROLES}, crypidian_market_signal_worker"

OLD_MARKET_INSTRUMENT_ROLES = (
    "crypidian_trading_runtime, crypidian_trainer_worker, "
    "crypidian_ingestion_worker, crypidian_backtest_worker"
)
NEW_MARKET_INSTRUMENT_ROLES = f"{OLD_MARKET_INSTRUMENT_ROLES}, crypidian_market_signal_worker"

OLD_FEATURE_SNAPSHOT_ROLES = "crypidian_trading_runtime"
NEW_FEATURE_SNAPSHOT_ROLES = "crypidian_trading_runtime, crypidian_market_signal_worker"


def upgrade() -> None:
    """Bổ sung crypidian_market_signal_worker vào policy workspace_isolation."""
    op.execute(f'ALTER POLICY workspace_isolation ON public."market_bar" TO {NEW_MARKET_BAR_ROLES}')
    op.execute(
        'ALTER POLICY workspace_isolation ON public."market_instrument" '
        f"TO {NEW_MARKET_INSTRUMENT_ROLES}"
    )
    op.execute(
        'ALTER POLICY workspace_isolation ON public."feature_snapshot" '
        f"TO {NEW_FEATURE_SNAPSHOT_ROLES}"
    )


def downgrade() -> None:
    """Khôi phục danh sách role tại revision c4e6a8b0d2f4."""
    op.execute(
        'ALTER POLICY workspace_isolation ON public."feature_snapshot" '
        f"TO {OLD_FEATURE_SNAPSHOT_ROLES}"
    )
    op.execute(
        'ALTER POLICY workspace_isolation ON public."market_instrument" '
        f"TO {OLD_MARKET_INSTRUMENT_ROLES}"
    )
    op.execute(f'ALTER POLICY workspace_isolation ON public."market_bar" TO {OLD_MARKET_BAR_ROLES}')
