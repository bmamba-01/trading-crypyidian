"""WP-06: cho replay-writer ghi kết quả theo đúng phạm vi workspace."""

from collections.abc import Sequence

from alembic import op

revision: str = "c4e6a8b0d2f4"
down_revision: str | None = "6e1a4c3d9f20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TRAINER = "crypidian_trainer_worker"
REPLAY_WRITER = "crypidian_replay_writer"
PERSISTENCE_TABLES = (
    "backtest_run",
    "backtest_trial",
    "backtest_report",
    "backtest_scenario",
    "backtest_trade_outcome",
)
OLD_MARKET_BAR_ROLES = (
    "crypidian_trading_runtime, crypidian_trainer_worker, "
    "crypidian_ingestion_worker, crypidian_backtest_worker"
)
NEW_MARKET_BAR_ROLES = f"{OLD_MARKET_BAR_ROLES}, crypidian_candidate_builder"


def upgrade() -> None:
    """Bổ sung writer vào policy sẵn có, giữ nguyên điều kiện workspace."""
    for table in PERSISTENCE_TABLES:
        op.execute(
            f'ALTER POLICY workspace_isolation ON public."{table}" TO {TRAINER}, {REPLAY_WRITER}'
        )
    op.execute(f'ALTER POLICY workspace_isolation ON public."market_bar" TO {NEW_MARKET_BAR_ROLES}')


def downgrade() -> None:
    """Khôi phục allowlist trainer-only trước khi tách replay writer."""
    op.execute(f'ALTER POLICY workspace_isolation ON public."market_bar" TO {OLD_MARKET_BAR_ROLES}')
    for table in PERSISTENCE_TABLES:
        op.execute(f'ALTER POLICY workspace_isolation ON public."{table}" TO {TRAINER}')
