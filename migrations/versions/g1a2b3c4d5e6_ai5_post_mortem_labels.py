"""AI-5 (CRY-236): bảng lưu bền vững nhãn rà soát hậu kiểm giao dịch (post-mortem).

Thay thế bộ nhớ tạm trong RAM của ``LearningPostMortemService`` bằng bảng PostgreSQL
``learning_post_mortem_label`` có RLS theo ``app.workspace_id`` và ``canonical_hash`` SHA-256.
Nhãn hậu kiểm vẫn là dữ liệu rà soát chờ đối soát, không tự dựng thành ``DatasetSample``
nếu thiếu quyền nguồn và lineage đặc trưng/outcome.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "g1a2b3c4d5e6"
down_revision: str | None = "f3a4b5c6d7e8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "learning_post_mortem_label"
ADMIN = "crypidian_admin_web"
ADMIN_SAFE = "crypidian_admin_web_safe"
_WORKSPACE = "workspace_id = NULLIF(pg_catalog.current_setting('app.workspace_id', true), '')::uuid"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("trade_id", sa.Uuid(), nullable=False),
        sa.Column("bot_id", sa.Uuid(), nullable=False),
        sa.Column("symbol", sa.String(32), nullable=False),
        sa.Column("original_signal", sa.String(16), nullable=False),
        sa.Column("counterfactual_action", sa.String(32), nullable=False),
        sa.Column("penalty_weight", sa.String(32), nullable=True),
        sa.Column("deviation_reason", sa.Text(), nullable=False),
        sa.Column("feature_snapshot_id", sa.String(128), nullable=True),
        sa.Column("ingested_by", sa.String(160), nullable=False),
        sa.Column("canonical_hash", sa.String(64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            ondelete="CASCADE",
            name="fk_learning_post_mortem_label_workspace",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_learning_post_mortem_label"),
        sa.UniqueConstraint(
            "workspace_id",
            "trade_id",
            name="uq_learning_post_mortem_label_workspace_trade",
        ),
    )
    op.create_index(
        "ix_learning_post_mortem_label_workspace_created",
        TABLE,
        ["workspace_id", "created_at"],
    )

    op.execute(f"ALTER TABLE public.{TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE public.{TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY learning_post_mortem_label_workspace_isolation ON public.{TABLE} "
        f"USING ({_WORKSPACE}) WITH CHECK ({_WORKSPACE})"
    )

    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{ADMIN}') THEN
                GRANT SELECT, INSERT, UPDATE ON TABLE public.{TABLE} TO {ADMIN};
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{ADMIN_SAFE}') THEN
                GRANT SELECT, INSERT, UPDATE ON TABLE public.{TABLE} TO {ADMIN_SAFE};
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{ADMIN_SAFE}') THEN
                REVOKE ALL PRIVILEGES ON TABLE public.{TABLE} FROM {ADMIN_SAFE};
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{ADMIN}') THEN
                REVOKE ALL PRIVILEGES ON TABLE public.{TABLE} FROM {ADMIN};
            END IF;
        END $$;
        """
    )
    op.execute(
        f"DROP POLICY IF EXISTS learning_post_mortem_label_workspace_isolation ON public.{TABLE}"
    )
    op.drop_index("ix_learning_post_mortem_label_workspace_created", table_name=TABLE)
    op.drop_table(TABLE)
