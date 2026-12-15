"""SEC-21/Task1 (CRY-470): mở rộng approval ledger, invariant DB và quyền process.

- Mở rộng ``approval_request`` với binding action/environment, subject/base version,
  expected_revision, canonical_payload/payload_hash/schema_version, required_approvals=1,
  expires_at/consumed_at/decision_reason, requested_by_user_id/decided_by_user_id.
- Backfill an toàn: ``PENDING`` legacy -> ``STALE`` (``LEGACY_UNBOUND``);
  ``workspace_settings_version`` ``PROPOSED``/``APPROVED`` chưa publish -> ``DRAFT`` và xóa
  metadata maker/checker inline, giữ nguyên lịch sử ``PUBLISHED``/``RETIRED``.
- Trigger chống ``DELETE``, chống đổi trường binding, và khóa chuyển trạng thái hợp lệ.
- Thu hồi ``DELETE`` và quyền ghi qua ``crypidian_app``/``crypidian_trading_runtime``;
  ``crypidian_admin_web`` chỉ còn ``SELECT, INSERT`` và ``UPDATE`` cột vòng đời.
- Chặn downgrade nếu đã có approval ledger được bind (``SEC21_DOWNGRADE_FORBIDDEN_BOUND_LEDGER``).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "h1b2c3d4e5f6"
down_revision: str | None = "g1a2b3c4d5e6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "approval_request"
_EMPTY_JSON_SHA256 = "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"
_STATUSES = "'PENDING', 'APPROVED', 'REJECTED', 'EXPIRED', 'CONSUMED', 'STALE', 'CANCELLED'"
_LIFECYCLE_UPDATE_COLS = (
    "status, decided_by, decided_by_user_id, decided_at, decision_reason, consumed_at, expires_at"
)


def upgrade() -> None:
    op.alter_column(
        TABLE,
        "status",
        existing_type=sa.String(16),
        type_=sa.String(24),
        existing_nullable=False,
    )
    op.add_column(TABLE, sa.Column("action", sa.String(64), nullable=True))
    op.add_column(TABLE, sa.Column("environment", sa.String(24), nullable=True))
    op.add_column(TABLE, sa.Column("subject_version_id", sa.Uuid(), nullable=True))
    op.add_column(TABLE, sa.Column("base_version_id", sa.Uuid(), nullable=True))
    op.add_column(TABLE, sa.Column("expected_revision", sa.Integer(), nullable=True))
    op.add_column(
        TABLE,
        sa.Column("canonical_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column(TABLE, sa.Column("payload_hash", sa.String(64), nullable=True))
    op.add_column(TABLE, sa.Column("schema_version", sa.Integer(), nullable=True))
    op.add_column(TABLE, sa.Column("required_approvals", sa.Integer(), nullable=True))
    op.add_column(TABLE, sa.Column("requested_by_user_id", sa.Uuid(), nullable=True))
    op.add_column(TABLE, sa.Column("decided_by_user_id", sa.Uuid(), nullable=True))
    op.add_column(TABLE, sa.Column("decision_reason", sa.Text(), nullable=True))
    op.add_column(TABLE, sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(TABLE, sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True))

    # Migrator là chủ sở hữu; nới FORCE trong transaction để backfill toàn bộ workspace.
    op.execute(f"ALTER TABLE public.{TABLE} NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.workspace_settings_version NO FORCE ROW LEVEL SECURITY")

    # Backfill các dòng legacy trước khi đặt NOT NULL & constraints
    op.execute(
        f"""
        UPDATE public.{TABLE}
           SET action = COALESCE(action, 'LEGACY_UNBOUND'),
               environment = COALESCE(environment, 'PAPER'),
               canonical_payload = COALESCE(canonical_payload, '{{}}'::jsonb),
               payload_hash = COALESCE(payload_hash, '{_EMPTY_JSON_SHA256}'),
               schema_version = COALESCE(schema_version, 1),
               required_approvals = COALESCE(required_approvals, 1),
               status = CASE WHEN status = 'PENDING' THEN 'STALE' ELSE status END,
               decision_reason = CASE
                   WHEN status = 'PENDING' THEN COALESCE(decision_reason, 'LEGACY_UNBOUND')
                   ELSE decision_reason
               END
        """
    )

    # Backfill workspace_settings_version chưa publish về DRAFT, bỏ metadata maker/checker inline
    op.execute(
        """
        ALTER TABLE public.workspace_settings_version
            DISABLE TRIGGER workspace_settings_history_immutable;
        UPDATE public.workspace_settings_version
           SET status = 'DRAFT',
               proposed_by = NULL,
               proposed_at = NULL,
               approved_by = NULL,
               approved_at = NULL
         WHERE status IN ('PROPOSED', 'APPROVED');
        ALTER TABLE public.workspace_settings_version
            ENABLE TRIGGER workspace_settings_history_immutable;
        """
    )
    op.execute("ALTER TABLE public.workspace_settings_version FORCE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE public.{TABLE} FORCE ROW LEVEL SECURITY")

    for col in (
        "action",
        "environment",
        "canonical_payload",
        "payload_hash",
        "schema_version",
        "required_approvals",
    ):
        op.alter_column(TABLE, col, nullable=False)

    op.create_foreign_key(
        "fk_approval_request_requested_by_user",
        TABLE,
        "user_account",
        ["requested_by_user_id"],
        ["id"],
    )
    op.create_foreign_key(
        "fk_approval_request_decided_by_user",
        TABLE,
        "user_account",
        ["decided_by_user_id"],
        ["id"],
    )
    op.create_check_constraint(
        op.f("ck_approval_request_status_valid"),
        TABLE,
        f"status IN ({_STATUSES})",
    )
    op.create_check_constraint(
        op.f("ck_approval_request_no_self_approval"),
        TABLE,
        "decided_by IS NULL OR decided_by <> requested_by",
    )
    op.create_check_constraint(
        op.f("ck_approval_request_no_self_approval_user"),
        TABLE,
        "requested_by_user_id IS NULL OR decided_by_user_id IS NULL "
        "OR decided_by_user_id <> requested_by_user_id",
    )
    op.create_check_constraint(
        op.f("ck_approval_request_required_approvals_one"),
        TABLE,
        "required_approvals = 1",
    )
    op.create_check_constraint(
        op.f("ck_approval_request_schema_positive"),
        TABLE,
        "schema_version >= 1",
    )
    op.create_check_constraint(
        op.f("ck_approval_request_consumed_consistent"),
        TABLE,
        "(status = 'CONSUMED') = (consumed_at IS NOT NULL)",
    )
    op.create_index(
        "ix_approval_request_open_scope",
        TABLE,
        ["workspace_id", "action", "subject_type", "subject_id"],
        postgresql_where=sa.text("status IN ('PENDING', 'APPROVED')"),
    )

    # Trigger chống DELETE, chống sửa trường binding bất biến, và khóa state machine
    op.execute(
        """
        CREATE FUNCTION public.sec21_guard_approval_request_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'SEC21_APPROVAL_DELETE_FORBIDDEN';
            END IF;

            IF (NEW.id, NEW.workspace_id, NEW.bot_id, NEW.trading_account_id,
                NEW.action, NEW.environment, NEW.subject_type, NEW.subject_id,
                NEW.subject_version_id, NEW.base_version_id, NEW.expected_revision,
                NEW.canonical_payload, NEW.payload_hash, NEW.schema_version,
                NEW.required_approvals, NEW.requested_by, NEW.requested_by_user_id,
                NEW.reason, NEW.created_at)
               IS DISTINCT FROM
               (OLD.id, OLD.workspace_id, OLD.bot_id, OLD.trading_account_id,
                OLD.action, OLD.environment, OLD.subject_type, OLD.subject_id,
                OLD.subject_version_id, OLD.base_version_id, OLD.expected_revision,
                OLD.canonical_payload, OLD.payload_hash, OLD.schema_version,
                OLD.required_approvals, OLD.requested_by, OLD.requested_by_user_id,
                OLD.reason, OLD.created_at) THEN
                RAISE EXCEPTION 'SEC21_APPROVAL_BINDING_IMMUTABLE';
            END IF;

            IF OLD.status = NEW.status THEN
                RETURN NEW;
            END IF;

            IF OLD.status = 'PENDING'
               AND NEW.status IN ('APPROVED', 'REJECTED', 'EXPIRED', 'STALE', 'CANCELLED') THEN
                RETURN NEW;
            END IF;

            IF OLD.status = 'APPROVED'
               AND NEW.status IN ('CONSUMED', 'STALE', 'EXPIRED', 'CANCELLED') THEN
                RETURN NEW;
            END IF;

            RAISE EXCEPTION 'SEC21_APPROVAL_INVALID_TRANSITION';
        END;
        $$
        """
    )
    op.execute(
        f"CREATE TRIGGER sec21_approval_request_guard "
        f"BEFORE UPDATE OR DELETE ON public.{TABLE} "
        f"FOR EACH ROW EXECUTE FUNCTION public.sec21_guard_approval_request_mutation()"
    )

    # Thu hồi quyền thừa trên approval_request; chỉ cấp lifecycle column UPDATE cho admin-web
    op.execute(f"REVOKE DELETE ON TABLE public.{TABLE} FROM PUBLIC")
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crypidian_app') THEN
                REVOKE INSERT, UPDATE, DELETE ON TABLE public.{TABLE} FROM crypidian_app;
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crypidian_trading_runtime') THEN
                REVOKE INSERT, UPDATE, DELETE ON TABLE public.{TABLE}
                    FROM crypidian_trading_runtime;
                GRANT SELECT ON TABLE public.{TABLE} TO crypidian_trading_runtime;
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crypidian_admin_web_safe') THEN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crypidian_admin_web') THEN
                    REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLE public.{TABLE}
                        FROM crypidian_admin_web;
                END IF;
                REVOKE UPDATE, DELETE ON TABLE public.{TABLE} FROM crypidian_admin_web_safe;
                GRANT SELECT, INSERT ON TABLE public.{TABLE} TO crypidian_admin_web_safe;
                GRANT UPDATE ({_LIFECYCLE_UPDATE_COLS})
                    ON TABLE public.{TABLE} TO crypidian_admin_web_safe;
            ELSIF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crypidian_admin_web') THEN
                REVOKE UPDATE, DELETE ON TABLE public.{TABLE} FROM crypidian_admin_web;
                GRANT SELECT, INSERT ON TABLE public.{TABLE} TO crypidian_admin_web;
                GRANT UPDATE ({_LIFECYCLE_UPDATE_COLS})
                    ON TABLE public.{TABLE} TO crypidian_admin_web;
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM public.{TABLE}
                 WHERE action <> 'LEGACY_UNBOUND' OR status = 'CONSUMED'
            ) THEN
                RAISE EXCEPTION 'SEC21_DOWNGRADE_FORBIDDEN_BOUND_LEDGER';
            END IF;
        END $$;
        """
    )
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crypidian_admin_web_safe') THEN
                REVOKE INSERT, UPDATE ON TABLE public.{TABLE} FROM crypidian_admin_web_safe;
                GRANT SELECT ON TABLE public.{TABLE} TO crypidian_admin_web_safe;
            ELSIF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crypidian_admin_web') THEN
                REVOKE INSERT, UPDATE ON TABLE public.{TABLE} FROM crypidian_admin_web;
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crypidian_app') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.{TABLE} TO crypidian_app;
            END IF;
        END $$;
        """
    )
    op.execute(f"DROP TRIGGER IF EXISTS sec21_approval_request_guard ON public.{TABLE}")
    op.execute("DROP FUNCTION IF EXISTS public.sec21_guard_approval_request_mutation()")
    op.drop_index("ix_approval_request_open_scope", table_name=TABLE)
    for name in (
        op.f("ck_approval_request_consumed_consistent"),
        op.f("ck_approval_request_schema_positive"),
        op.f("ck_approval_request_required_approvals_one"),
        op.f("ck_approval_request_no_self_approval_user"),
        op.f("ck_approval_request_no_self_approval"),
        op.f("ck_approval_request_status_valid"),
    ):
        op.drop_constraint(name, TABLE, type_="check")
    op.drop_constraint("fk_approval_request_decided_by_user", TABLE, type_="foreignkey")
    op.drop_constraint("fk_approval_request_requested_by_user", TABLE, type_="foreignkey")
    for col in (
        "consumed_at",
        "expires_at",
        "decision_reason",
        "decided_by_user_id",
        "requested_by_user_id",
        "required_approvals",
        "schema_version",
        "payload_hash",
        "canonical_payload",
        "expected_revision",
        "base_version_id",
        "subject_version_id",
        "environment",
        "action",
    ):
        op.drop_column(TABLE, col)
    op.alter_column(
        TABLE,
        "status",
        existing_type=sa.String(24),
        type_=sa.String(16),
        existing_nullable=False,
    )
