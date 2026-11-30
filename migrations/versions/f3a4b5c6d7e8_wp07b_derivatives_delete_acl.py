"""WP-07B: cấp quyền DELETE kèm RLS retention cho worker trên derivatives_snapshot."""

from collections.abc import Sequence

from alembic import op

revision: str = "f3a4b5c6d7e8"
down_revision: str | None = "e2f3a4b5c6d7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "derivatives_snapshot"
_POLICY = "derivatives_snapshot_writer_delete"
_WRITER = "crypidian_ingestion_worker"


def upgrade() -> None:
    """Cho phép worker thu thập xóa bản ghi quá hạn retention 90 ngày theo đúng workspace RLS."""
    op.execute(
        f"""
        CREATE POLICY {_POLICY} ON public.{_TABLE}
        FOR DELETE TO {_WRITER}
        USING (
            workspace_id = NULLIF(pg_catalog.current_setting('app.workspace_id', true), '')::uuid
            AND expires_at <= clock_timestamp()
        )
        """
    )
    op.execute(f"GRANT DELETE ON TABLE public.{_TABLE} TO {_WRITER}")


def downgrade() -> None:
    """Thu hồi quyền DELETE và policy retention trên derivatives_snapshot."""
    op.execute(f"REVOKE DELETE ON TABLE public.{_TABLE} FROM {_WRITER}")
    op.execute(f"DROP POLICY IF EXISTS {_POLICY} ON public.{_TABLE}")
