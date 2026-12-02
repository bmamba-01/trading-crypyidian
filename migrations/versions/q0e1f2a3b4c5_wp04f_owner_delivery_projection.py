"""WP-04F Review 5 (CRY-492): Thu hẹp quyền Admin Web đọc delivery ledger qua projection DB.

- Tạo ``public.wp04f_project_owner_deliveries(uuid, uuid, uuid[])`` (``SECURITY DEFINER``)
  khóa cứng ``app.workspace_id``, ``app.membership_id`` và ``wp04f_is_active_owner``; chỉ trả
  ``outbox_event_id``, ``delivery_status``, ``delivery_attempts``, ``delivery_last_error_code``,
  ``delivery_completed_at`` cho đúng Owner đang đăng nhập (không trả ``telegram_binding_id``,
  ``membership_id``, ``manifest_id``, lease fields hay recipient metadata).
- Thu hồi ``SELECT`` trực tiếp trên ``owner_notification_delivery`` khỏi ``crypidian_admin_web``
  và gỡ policy ``owner_alert_delivery_admin_select``.
- ``downgrade()`` khôi phục policy + ``GRANT SELECT`` trước đó và gỡ function.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "q0e1f2a3b4c5"
down_revision: str | Sequence[str] | None = "p9d0e1f2a3b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ADMIN = "crypidian_admin_web"
DELIVERY_TABLE = "owner_notification_delivery"
FN_NAME = "wp04f_project_owner_deliveries"
_WORKSPACE = "workspace_id = NULLIF(pg_catalog.current_setting('app.workspace_id', true), '')::uuid"
_CURRENT_MEMBERSHIP = "NULLIF(pg_catalog.current_setting('app.membership_id', true), '')::uuid"


def upgrade() -> None:
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION public.{FN_NAME}(
            target_workspace uuid,
            target_membership uuid,
            event_ids uuid[] DEFAULT NULL
        ) RETURNS TABLE (
            outbox_event_id uuid,
            delivery_status text,
            delivery_attempts integer,
            delivery_last_error_code text,
            delivery_completed_at timestamptz
        )
        LANGUAGE plpgsql
        STABLE
        SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        AS $$
        DECLARE
            current_ws uuid := NULLIF(
                pg_catalog.current_setting('app.workspace_id', true), ''
            )::uuid;
            current_mem uuid := NULLIF(
                pg_catalog.current_setting('app.membership_id', true), ''
            )::uuid;
        BEGIN
            IF target_workspace IS NULL OR target_membership IS NULL THEN
                RETURN;
            END IF;
            IF target_workspace IS DISTINCT FROM current_ws THEN
                RETURN;
            END IF;
            IF target_membership IS DISTINCT FROM current_mem THEN
                RETURN;
            END IF;
            IF NOT public.wp04f_is_active_owner(target_workspace, target_membership) THEN
                RETURN;
            END IF;
            IF event_ids IS NOT NULL AND array_length(event_ids, 1) IS NULL THEN
                RETURN;
            END IF;

            RETURN QUERY
            SELECT DISTINCT ON (d.outbox_event_id)
                d.outbox_event_id,
                d.state::text AS delivery_status,
                d.attempts::integer AS delivery_attempts,
                d.last_error_code::text AS delivery_last_error_code,
                d.completed_at AS delivery_completed_at
            FROM public.{DELIVERY_TABLE} d
            WHERE d.workspace_id = target_workspace
              AND d.membership_id = target_membership
              AND (event_ids IS NULL OR d.outbox_event_id = ANY(event_ids))
            ORDER BY d.outbox_event_id, d.created_at DESC, d.id DESC;
        END;
        $$;
        """
    )
    op.execute(f"REVOKE ALL ON FUNCTION public.{FN_NAME}(uuid, uuid, uuid[]) FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION public.{FN_NAME}(uuid, uuid, uuid[]) TO {ADMIN}")
    op.execute(f"DROP POLICY IF EXISTS {DELIVERY_TABLE}_admin_select ON public.{DELIVERY_TABLE}")
    op.execute(f"REVOKE SELECT ON TABLE public.{DELIVERY_TABLE} FROM {ADMIN}")


def downgrade() -> None:
    op.execute(f"GRANT SELECT ON TABLE public.{DELIVERY_TABLE} TO {ADMIN}")
    op.execute(
        f"CREATE POLICY {DELIVERY_TABLE}_admin_select ON public.{DELIVERY_TABLE} FOR SELECT "
        f"TO {ADMIN} USING (membership_id = {_CURRENT_MEMBERSHIP} "
        f"AND public.wp04f_is_active_owner(workspace_id, membership_id))"
    )
    op.execute(f"REVOKE EXECUTE ON FUNCTION public.{FN_NAME}(uuid, uuid, uuid[]) FROM {ADMIN}")
    op.execute(f"DROP FUNCTION IF EXISTS public.{FN_NAME}(uuid, uuid, uuid[])")
