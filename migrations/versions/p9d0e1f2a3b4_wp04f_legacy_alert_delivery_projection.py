"""WP-04F Review 4 (CRY-491): Projection DB đồng bộ attempts/lỗi legacy CRY-274 từ delivery ledger.

- Tạo function ``public.wp04f_project_legacy_alert_delivery(uuid, uuid[])`` (``SECURITY DEFINER``)
  khóa cứng ``app.workspace_id`` + ``wp04f_is_active_owner`` + 28 allowlist event types.
- Khi event đã có ``owner_notification_recipient_manifest``: trả ``SUM(d.attempts)`` và mã lỗi
  an toàn (1 mã duy nhất hoặc ``'MULTIPLE_DELIVERY_ERRORS'`` khi có nhiều mã khác nhau).
- Khi event legacy chưa có manifest: giữ ``outbox_event.attempts`` và
  ``outbox_event.last_error_code``.
- Chỉ cấp ``EXECUTE`` cho ``crypidian_admin_web``, thu hồi khỏi ``PUBLIC``, không cấp ``SELECT``
  trực tiếp trên ``owner_notification_delivery`` hay ``owner_notification_recipient_manifest``.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "p9d0e1f2a3b4"
down_revision: str | Sequence[str] | None = "o8c9d0e1f2a3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ADMIN = "crypidian_admin_web"
FN_NAME = "wp04f_project_legacy_alert_delivery"
MULTIPLE_DELIVERY_ERRORS = "MULTIPLE_DELIVERY_ERRORS"

_ALLOWLIST_EVENTS = (
    "bot.paused",
    "bot.resumed",
    "bot.killed",
    "bot.kill_released",
    "bot.disabled",
    "bot.enabled",
    "workspace.flatten.confirmed",
    "workspace.flatten.failed",
    "account.foreign_activity.detected",
    "incident.foreign_activity.detected",
    "learning.incident.entry_hold.confirmed",
    "learning.incident.entry_hold.released",
    "ops.circuit_breaker.tripped",
    "ops.circuit_breaker.resumed",
    "settings.published",
    "settings.rolled_back",
    "risk.capacity_breach_after_tightening",
    "risk_appetite.published",
    "strategy_release.published",
    "strategy_release.retired",
    "watchlist.version_created",
    "approval.requested",
    "approval.approved",
    "approval.rejected",
    "approval.stale",
    "approval.consumed",
    "approval.cancelled",
    "approval.expired",
)


def upgrade() -> None:
    events_sql = ", ".join(f"'{item}'" for item in _ALLOWLIST_EVENTS)
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION public.{FN_NAME}(
            target_workspace uuid,
            event_ids uuid[]
        ) RETURNS TABLE (
            outbox_event_id uuid,
            has_manifest boolean,
            total_attempts integer,
            last_error_code text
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
            IF target_workspace IS NULL
               OR event_ids IS NULL
               OR array_length(event_ids, 1) IS NULL THEN
                RETURN;
            END IF;
            IF target_workspace IS DISTINCT FROM current_ws THEN
                RETURN;
            END IF;
            IF NOT public.wp04f_is_active_owner(target_workspace, current_mem) THEN
                RETURN;
            END IF;

            RETURN QUERY
            SELECT
                o.id AS outbox_event_id,
                BOOL_OR(m.id IS NOT NULL) AS has_manifest,
                CASE
                    WHEN BOOL_OR(m.id IS NOT NULL)
                        THEN COALESCE(SUM(d.attempts), 0)::integer
                    ELSE MAX(o.attempts)::integer
                END AS total_attempts,
                CASE
                    WHEN BOOL_OR(m.id IS NOT NULL) THEN
                        CASE
                            WHEN COUNT(DISTINCT NULLIF(btrim(d.last_error_code), '')) = 0 THEN NULL
                            WHEN COUNT(DISTINCT NULLIF(btrim(d.last_error_code), '')) = 1
                                THEN MAX(NULLIF(btrim(d.last_error_code), ''))
                            ELSE '{MULTIPLE_DELIVERY_ERRORS}'
                        END
                    ELSE MAX(NULLIF(btrim(o.last_error_code), ''))
                END AS last_error_code
            FROM public.outbox_event o
            LEFT JOIN public.owner_notification_recipient_manifest m
                ON m.workspace_id = o.workspace_id
               AND m.outbox_event_id = o.id
            LEFT JOIN public.owner_notification_delivery d
                ON d.workspace_id = o.workspace_id
               AND d.outbox_event_id = o.id
            WHERE o.workspace_id = target_workspace
              AND o.id = ANY(event_ids)
              AND o.event_type IN ({events_sql})
            GROUP BY o.id;
        END;
        $$;
        """
    )
    op.execute(f"REVOKE ALL ON FUNCTION public.{FN_NAME}(uuid, uuid[]) FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION public.{FN_NAME}(uuid, uuid[]) TO {ADMIN}")
    # Migration runner (chủ sở hữu SECURITY DEFINER function) cần policy đọc scoped theo
    # app.workspace_id trên manifest & delivery vì hai bảng bật FORCE ROW LEVEL SECURITY.
    op.execute(
        """
        DO $$
        BEGIN
            EXECUTE format(
                'CREATE POLICY wp04f_legacy_proj_manifest_select '
                'ON public.owner_notification_recipient_manifest '
                'FOR SELECT TO %I USING (workspace_id = NULLIF('
                'pg_catalog.current_setting(''app.workspace_id'', true), '''')::uuid)',
                current_user
            );
            EXECUTE format(
                'CREATE POLICY wp04f_legacy_proj_delivery_select '
                'ON public.owner_notification_delivery '
                'FOR SELECT TO %I USING (workspace_id = NULLIF('
                'pg_catalog.current_setting(''app.workspace_id'', true), '''')::uuid)',
                current_user
            );
        END $$;
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP POLICY IF EXISTS wp04f_legacy_proj_delivery_select "
        "ON public.owner_notification_delivery"
    )
    op.execute(
        "DROP POLICY IF EXISTS wp04f_legacy_proj_manifest_select "
        "ON public.owner_notification_recipient_manifest"
    )
    op.execute(f"REVOKE EXECUTE ON FUNCTION public.{FN_NAME}(uuid, uuid[]) FROM {ADMIN}")
    op.execute(f"DROP FUNCTION IF EXISTS public.{FN_NAME}(uuid, uuid[])")
