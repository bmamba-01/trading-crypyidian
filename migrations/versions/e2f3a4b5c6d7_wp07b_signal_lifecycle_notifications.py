"""WP-07B: thông báo vòng đời tín hiệu Telegram (INVALIDATION/EXPIRY) và quyền signal_outcome.

Thêm bảng ``telegram_signal_lifecycle_notification`` theo mô hình idempotent của
``telegram_trade_notification`` (mỗi ``(workspace_id, subscription_id, decision_id, event_kind)``
tối đa một hàng), RLS theo ``_BOT_SCOPE`` và cấp quyền đọc hẹp theo cột trên ``signal_outcome``
cho ``crypidian_signal_worker`` để phát hiện tín hiệu mất hiệu lực mà không chạm order/ledger.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e2f3a4b5c6d7"
down_revision: str | None = "d0e1f2a3b4c5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ADMIN = "crypidian_admin_web"
WORKER = "crypidian_signal_worker"
TABLE = "telegram_signal_lifecycle_notification"
_WORKSPACE = "workspace_id = NULLIF(pg_catalog.current_setting('app.workspace_id', true), '')::uuid"
_BOT = "NULLIF(pg_catalog.current_setting('app.bot_id', true), '')::uuid"
_BOT_SCOPE = f"{_WORKSPACE} AND bot_id = {_BOT}"
_STATUSES = "'PENDING', 'PROCESSING', 'SENT', 'DEAD', 'FILTERED', 'SUPPRESSED'"
_DELIVERY_UPDATE_COLUMNS = (
    "status, attempts, available_at, lease_owner, lease_expires_at, sent_at, last_error_code"
)
_SIGNAL_OUTCOME_COLUMNS = (
    "workspace_id, bot_id, decision_id, status, invalidated, first_touch, stop_price, "
    "horizon_bars, scored_at"
)
_SIGNAL_OUTCOME_POLICY = "telegram_signal_outcome_worker_select"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("bot_id", sa.Uuid(), nullable=False),
        sa.Column("subscription_id", sa.Uuid(), nullable=False),
        sa.Column("decision_id", sa.Uuid(), nullable=False),
        sa.Column("event_kind", sa.String(16), nullable=False),
        sa.Column("reason_code", sa.String(80), nullable=False),
        sa.Column("detail_vi", sa.String(300), nullable=False),
        sa.Column("status", sa.String(16), server_default=sa.text("'PENDING'"), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "available_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("lease_owner", sa.String(120), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(120), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "event_kind IN ('INVALIDATION', 'EXPIRY')",
            name="telegram_signal_lifecycle_kind_valid",
        ),
        sa.CheckConstraint(
            f"status IN ({_STATUSES})",
            name="telegram_signal_lifecycle_status_valid",
        ),
        sa.CheckConstraint(
            "attempts >= 0",
            name="telegram_signal_lifecycle_attempts_nonnegative",
        ),
        sa.CheckConstraint(
            "(status = 'SENT') = (sent_at IS NOT NULL)",
            name="telegram_signal_lifecycle_sent_consistent",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "bot_id", "subscription_id"],
            [
                "telegram_signal_subscription.workspace_id",
                "telegram_signal_subscription.bot_id",
                "telegram_signal_subscription.id",
            ],
            ondelete="CASCADE",
            name="fk_telegram_signal_lifecycle_subscription",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "decision_id"],
            ["bot_decision.workspace_id", "bot_decision.id"],
            ondelete="CASCADE",
            name="fk_telegram_signal_lifecycle_decision",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_telegram_signal_lifecycle_notification")),
        sa.UniqueConstraint("workspace_id", "id", name="uq_telegram_signal_lifecycle_workspace_id"),
        sa.UniqueConstraint(
            "workspace_id",
            "subscription_id",
            "decision_id",
            "event_kind",
            name="uq_telegram_signal_lifecycle_event",
        ),
    )
    op.create_index(
        "ix_telegram_signal_lifecycle_ready",
        TABLE,
        ["workspace_id", "bot_id", "status", "available_at"],
    )

    op.execute(f'ALTER TABLE public."{TABLE}" ENABLE ROW LEVEL SECURITY')
    op.execute(f'ALTER TABLE public."{TABLE}" FORCE ROW LEVEL SECURITY')
    op.execute(f"REVOKE ALL ON TABLE public.{TABLE} FROM PUBLIC, crypidian_app")
    op.execute(
        f"CREATE POLICY {TABLE}_admin_select ON public.{TABLE} "
        f"FOR SELECT TO {ADMIN} USING ({_WORKSPACE})"
    )
    op.execute(f"GRANT SELECT ON TABLE public.{TABLE} TO {ADMIN}")
    op.execute(f"GRANT SELECT, INSERT ON TABLE public.{TABLE} TO {WORKER}")
    op.execute(f"GRANT UPDATE ({_DELIVERY_UPDATE_COLUMNS}) ON TABLE public.{TABLE} TO {WORKER}")

    for action, clause in (
        ("select", f"FOR SELECT TO {WORKER} USING ({_BOT_SCOPE})"),
        ("insert", f"FOR INSERT TO {WORKER} WITH CHECK ({_BOT_SCOPE})"),
        ("update", f"FOR UPDATE TO {WORKER} USING ({_BOT_SCOPE}) WITH CHECK ({_BOT_SCOPE})"),
    ):
        op.execute(f"CREATE POLICY {TABLE}_worker_{action} ON public.{TABLE} {clause}")

    op.execute(
        f"CREATE POLICY {_SIGNAL_OUTCOME_POLICY} ON public.signal_outcome "
        f"FOR SELECT TO {WORKER} USING ({_BOT_SCOPE})"
    )
    op.execute(
        f"GRANT SELECT ({_SIGNAL_OUTCOME_COLUMNS}) ON TABLE public.signal_outcome TO {WORKER}"
    )

    # Bảo vệ boundary: không cấp ghi trên signal_outcome hay bất kỳ bảng order/ledger nào.
    op.execute(
        f"""DO $$ BEGIN
            IF pg_catalog.has_table_privilege('{WORKER}', 'public.signal_outcome', 'SELECT')
                OR pg_catalog.has_any_column_privilege(
                    '{WORKER}', 'public.signal_outcome', 'INSERT'
                )
                OR pg_catalog.has_any_column_privilege(
                    '{WORKER}', 'public.signal_outcome', 'UPDATE'
                )
                OR pg_catalog.has_table_privilege('{WORKER}', 'public.signal_outcome', 'DELETE')
                OR EXISTS (
                    SELECT 1 FROM unnest(ARRAY[
                        'order_intent', 'fill', 'trade', 'trade_cost', 'position_event',
                        'risk_decision', 'risk_reservation', 'venue_order_intent',
                        'venue_order_transition', 'exchange_order'
                    ]) AS t(table_name)
                    CROSS JOIN unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE'])
                        AS p(privilege)
                    WHERE pg_catalog.has_table_privilege(
                        '{WORKER}', t.table_name, p.privilege
                    )
                )
                OR EXISTS (
                    SELECT 1 FROM unnest(ARRAY[
                        'order_intent', 'fill', 'trade', 'trade_cost', 'position_event',
                        'risk_decision', 'risk_reservation', 'venue_order_intent',
                        'venue_order_transition', 'exchange_order'
                    ]) AS t(table_name)
                    CROSS JOIN unnest(ARRAY['INSERT', 'UPDATE', 'REFERENCES'])
                        AS p(privilege)
                    WHERE pg_catalog.has_any_column_privilege(
                        '{WORKER}', t.table_name, p.privilege
                    )
                ) THEN
                RAISE EXCEPTION 'WP07_SIGNAL_LIFECYCLE_PRIVILEGE_TOO_WIDE';
            END IF;
        END $$"""
    )


def downgrade() -> None:
    op.execute(
        f"""DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM public.{TABLE}) THEN
                RAISE EXCEPTION 'WP07_SIGNAL_LIFECYCLE_DOWNGRADE_REQUIRES_EXPORT';
            END IF;
        END $$"""
    )
    op.execute(
        f"REVOKE SELECT ({_SIGNAL_OUTCOME_COLUMNS}) ON TABLE public.signal_outcome FROM {WORKER}"
    )
    op.execute(f"DROP POLICY {_SIGNAL_OUTCOME_POLICY} ON public.signal_outcome")
    for action in ("select", "insert", "update"):
        op.execute(f"DROP POLICY {TABLE}_worker_{action} ON public.{TABLE}")
    op.execute(f"DROP POLICY {TABLE}_admin_select ON public.{TABLE}")
    op.drop_index("ix_telegram_signal_lifecycle_ready", table_name=TABLE)
    op.drop_table(TABLE)
