"""WP-04F Task 1 (CRY-479): Recipient snapshot manifest & Owner delivery ledger.

Tạo hai bảng:
1. ``owner_notification_recipient_manifest``: snapshot duy nhất theo
   ``(workspace_id, outbox_event_id)``, luôn ghi kể cả ``recipient_count = 0`` để khóa cứng
   tập Owner nhận thông báo cho mỗi outbox event.
2. ``owner_notification_delivery``: trạng thái gửi độc lập theo
   ``(workspace_id, outbox_event_id, telegram_binding_id)`` với state/attempts/lease/
   available/completed/error và index claim-ready.

Bảo mật:
- Bật ``ENABLE`` và ``FORCE ROW LEVEL SECURITY`` theo ``app.workspace_id``.
- ``REVOKE ALL`` từ ``PUBLIC`` và ``crypidian_app``.
- ``crypidian_admin_web``: chỉ ``SELECT`` trong phạm vi workspace.
- ``crypidian_signal_worker``:
  * ``owner_notification_recipient_manifest``: chỉ ``SELECT, INSERT`` (không UPDATE/DELETE).
  * ``owner_notification_delivery``: chỉ ``SELECT, INSERT`` và ``UPDATE`` trên đúng 7 cột
    ``(state, attempts, available_at, lease_owner, lease_expires_at, completed_at,``
    ``last_error_code)``.
- ``downgrade()`` fail-closed nếu còn bản ghi manifest/delivery (không xóa thầm evidence).
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "j3d4e5f6a7b8"
down_revision: str | None = "i2c3d4e5f6a7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MANIFEST_TABLE = "owner_notification_recipient_manifest"
DELIVERY_TABLE = "owner_notification_delivery"
ADMIN = "crypidian_admin_web"
WORKER = "crypidian_signal_worker"
_WORKSPACE = "workspace_id = NULLIF(pg_catalog.current_setting('app.workspace_id', true), '')::uuid"
_DELIVERY_STATES = "'PENDING', 'PROCESSING', 'SENT', 'DEAD', 'CANCELLED'"
_DELIVERY_UPDATE_COLUMNS = (
    "state, attempts, available_at, lease_owner, lease_expires_at, completed_at, last_error_code"
)


def upgrade() -> None:
    op.create_table(
        MANIFEST_TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("outbox_event_id", sa.Uuid(), nullable=False),
        sa.Column(
            "resolved_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("recipient_count", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "recipient_count >= 0",
            name="owner_notif_manifest_recipient_count_nonnegative",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            ondelete="CASCADE",
            name="fk_owner_notif_manifest_workspace",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "outbox_event_id"],
            ["outbox_event.workspace_id", "outbox_event.id"],
            ondelete="CASCADE",
            name="fk_owner_notif_manifest_outbox_event",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_owner_notification_recipient_manifest")),
        sa.UniqueConstraint("workspace_id", "id", name="uq_owner_notif_manifest_workspace_id"),
        sa.UniqueConstraint(
            "workspace_id", "outbox_event_id", name="uq_owner_notif_manifest_event"
        ),
    )
    op.create_index(
        "ix_owner_notif_manifest_resolved",
        MANIFEST_TABLE,
        ["workspace_id", "resolved_at"],
    )

    op.create_table(
        DELIVERY_TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("manifest_id", sa.Uuid(), nullable=False),
        sa.Column("outbox_event_id", sa.Uuid(), nullable=False),
        sa.Column("telegram_binding_id", sa.Uuid(), nullable=False),
        sa.Column("membership_id", sa.Uuid(), nullable=False),
        sa.Column("state", sa.String(24), server_default=sa.text("'PENDING'"), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "available_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("lease_owner", sa.String(120), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(120), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            f"state IN ({_DELIVERY_STATES})",
            name="owner_notif_delivery_state_valid",
        ),
        sa.CheckConstraint("attempts >= 0", name="owner_notif_delivery_attempts_nonnegative"),
        sa.CheckConstraint(
            "(state IN ('SENT', 'DEAD', 'CANCELLED')) = (completed_at IS NOT NULL)",
            name="owner_notif_delivery_completed_consistent",
        ),
        sa.CheckConstraint(
            "(state = 'PROCESSING') = (lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL)",
            name="owner_notif_delivery_lease_consistent",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            ondelete="CASCADE",
            name="fk_owner_notif_delivery_workspace",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "manifest_id"],
            [f"{MANIFEST_TABLE}.workspace_id", f"{MANIFEST_TABLE}.id"],
            ondelete="CASCADE",
            name="fk_owner_notif_delivery_manifest",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "outbox_event_id"],
            ["outbox_event.workspace_id", "outbox_event.id"],
            ondelete="CASCADE",
            name="fk_owner_notif_delivery_outbox_event",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "telegram_binding_id"],
            ["telegram_binding.workspace_id", "telegram_binding.id"],
            ondelete="CASCADE",
            name="fk_owner_notif_delivery_binding",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "membership_id"],
            ["user_membership.workspace_id", "user_membership.id"],
            ondelete="CASCADE",
            name="fk_owner_notif_delivery_membership",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_owner_notification_delivery")),
        sa.UniqueConstraint("workspace_id", "id", name="uq_owner_notif_delivery_workspace_id"),
        sa.UniqueConstraint(
            "workspace_id",
            "outbox_event_id",
            "telegram_binding_id",
            name="uq_owner_notif_delivery_event_binding",
        ),
    )
    op.create_index(
        "ix_owner_notif_delivery_claim_ready",
        DELIVERY_TABLE,
        ["workspace_id", "state", "available_at", "created_at"],
    )

    # FORCE RLS và thu hồi quyền mặc định từ PUBLIC / crypidian_app
    for table in (MANIFEST_TABLE, DELIVERY_TABLE):
        op.execute(f'ALTER TABLE public."{table}" ENABLE ROW LEVEL SECURITY')
        op.execute(f'ALTER TABLE public."{table}" FORCE ROW LEVEL SECURITY')
        op.execute(f"REVOKE ALL ON TABLE public.{table} FROM PUBLIC, crypidian_app")
        op.execute(f"GRANT SELECT ON TABLE public.{table} TO {ADMIN}")
        op.execute(
            f"CREATE POLICY {table}_admin_select ON public.{table} "
            f"FOR SELECT TO {ADMIN} USING ({_WORKSPACE})"
        )

    # Signal worker: manifest chỉ SELECT + INSERT (append-only, không UPDATE/DELETE)
    op.execute(f"GRANT SELECT, INSERT ON TABLE public.{MANIFEST_TABLE} TO {WORKER}")
    op.execute(
        f"CREATE POLICY {MANIFEST_TABLE}_worker_select ON public.{MANIFEST_TABLE} "
        f"FOR SELECT TO {WORKER} USING ({_WORKSPACE})"
    )
    op.execute(
        f"CREATE POLICY {MANIFEST_TABLE}_worker_insert ON public.{MANIFEST_TABLE} "
        f"FOR INSERT TO {WORKER} WITH CHECK ({_WORKSPACE})"
    )

    # Signal worker: delivery chỉ SELECT, INSERT và UPDATE trên đúng 7 cột claim/transition
    op.execute(f"GRANT SELECT, INSERT ON TABLE public.{DELIVERY_TABLE} TO {WORKER}")
    op.execute(
        f"GRANT UPDATE ({_DELIVERY_UPDATE_COLUMNS}) ON TABLE public.{DELIVERY_TABLE} TO {WORKER}"
    )
    for action, clause in (
        ("select", f"FOR SELECT TO {WORKER} USING ({_WORKSPACE})"),
        ("insert", f"FOR INSERT TO {WORKER} WITH CHECK ({_WORKSPACE})"),
        ("update", f"FOR UPDATE TO {WORKER} USING ({_WORKSPACE}) WITH CHECK ({_WORKSPACE})"),
    ):
        op.execute(
            f"CREATE POLICY {DELIVERY_TABLE}_worker_{action} ON public.{DELIVERY_TABLE} {clause}"
        )


def downgrade() -> None:
    # Fail-closed: cấm xóa thầm dữ liệu khi còn snapshot hoặc delivery evidence
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.{DELIVERY_TABLE})
               OR EXISTS (SELECT 1 FROM public.{MANIFEST_TABLE}) THEN
                RAISE EXCEPTION 'WP04F_DOWNGRADE_BLOCKED_EVIDENCE_PRESENT';
            END IF;
        END
        $$;
        """
    )
    op.drop_index("ix_owner_notif_delivery_claim_ready", table_name=DELIVERY_TABLE)
    op.drop_table(DELIVERY_TABLE)
    op.drop_index("ix_owner_notif_manifest_resolved", table_name=MANIFEST_TABLE)
    op.drop_table(MANIFEST_TABLE)
