"""WP-04F Task5: giới hạn quyền đọc lịch sử notification theo Owner và workspace."""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "n7b8c9d0e1f2"
down_revision: str | Sequence[str] | None = "m6a7b8c9d0e1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ADMIN = "crypidian_admin_web"
SCOPE_OWNER = "crypidian_admin_report_scope_owner"
MANIFEST_TABLE = "owner_notification_recipient_manifest"
DELIVERY_TABLE = "owner_notification_delivery"

# Phải khớp OPERATIONAL_ALERT_EVENT_TYPES; không cấp quyền đọc signal/trade outbox.
_OWNER_NOTIFICATION_EVENT_TYPES = (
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

_EVENT_LIST = ", ".join(f"'{event_type}'" for event_type in _OWNER_NOTIFICATION_EVENT_TYPES)
_WORKSPACE = "workspace_id = NULLIF(pg_catalog.current_setting('app.workspace_id', true), '')::uuid"
_MEMBERSHIP = (
    "membership_id = NULLIF(pg_catalog.current_setting('app.membership_id', true), '')::uuid"
)
_OUTBOX_COLUMNS = (
    "workspace_id, id, event_type, aggregate_type, aggregate_id, occurred_at, created_at, payload"
)
_LEGACY_ALERT_EVENT_TYPES = (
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
)
_LEGACY_ALERT_EVENT_LIST = ", ".join(f"'{event_type}'" for event_type in _LEGACY_ALERT_EVENT_TYPES)
_LEGACY_ALERT_COLUMNS = (
    "workspace_id, id, event_type, payload, status, attempts, last_error_code, "
    "created_at, available_at, completed_at"
)
_OWNER_SCOPE_FUNCTION = """
CREATE FUNCTION public.wp04f_owner_notification_owner_scope(target_workspace_id uuid)
RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public
SET row_security = on
AS $function$
    SELECT target_workspace_id = NULLIF(current_setting('app.workspace_id', true), '')::uuid
       AND NULLIF(current_setting('app.membership_id', true), '') IS NOT NULL
       AND EXISTS (
            SELECT 1 FROM public.user_membership AS m
            WHERE m.workspace_id = target_workspace_id
              AND m.id = NULLIF(current_setting('app.membership_id', true), '')::uuid
              AND m.status = 'ACTIVE'
       )
       AND EXISTS (
            SELECT 1 FROM public.role_binding AS r
            WHERE r.workspace_id = target_workspace_id
              AND r.membership_id = NULLIF(current_setting('app.membership_id', true), '')::uuid
              AND lower(r.role) = 'owner'
       )
$function$
"""
_LEGACY_ALERT_PROJECTION_FUNCTION = f"""
CREATE FUNCTION public.wp04f_legacy_operational_alerts(
    target_workspace_id uuid,
    include_delivered boolean,
    max_rows integer
)
RETURNS TABLE (
    event_id uuid,
    event_type text,
    mode text,
    bot_id text,
    reason text,
    status text,
    attempts integer,
    last_error_code text,
    created_at timestamp with time zone,
    available_at timestamp with time zone,
    completed_at timestamp with time zone
)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public
SET row_security = on
AS $function$
    SELECT e.id,
           e.event_type::text,
           e.payload ->> 'mode',
           e.payload ->> 'bot_id',
           COALESCE(
               NULLIF(e.payload ->> 'reason', ''),
               NULLIF(e.payload ->> 'detail', ''),
               NULLIF(e.payload ->> 'detail_vi', ''),
               NULLIF(e.payload ->> 'resolution_reason', ''),
               NULLIF(e.payload ->> 'summary', ''),
               NULLIF(e.payload ->> 'error_code', ''),
               CASE WHEN jsonb_typeof(e.payload -> 'reasons') = 'array'
                    THEN (SELECT string_agg(value, ', ')
                          FROM jsonb_array_elements_text(e.payload -> 'reasons'))
               END
           ),
           e.status::text,
           e.attempts,
           e.last_error_code::text,
           e.created_at,
           e.available_at,
           e.completed_at
    FROM public.outbox_event AS e
    WHERE target_workspace_id = NULLIF(
              pg_catalog.current_setting('app.workspace_id', true), ''
          )::uuid
      AND e.workspace_id = target_workspace_id
      AND e.event_type IN ({_LEGACY_ALERT_EVENT_LIST})
      AND (include_delivered OR e.status <> 'DELIVERED')
    ORDER BY e.created_at DESC, e.id DESC
    LIMIT LEAST(GREATEST(COALESCE(max_rows, 50), 1), 200)
$function$
"""


def upgrade() -> None:
    """Cấp quyền đọc cột tối thiểu và ràng buộc mọi hàng theo Owner hiện tại."""
    op.execute(_OWNER_SCOPE_FUNCTION)
    op.execute(
        f"ALTER FUNCTION public.wp04f_owner_notification_owner_scope(uuid) OWNER TO {SCOPE_OWNER}"
    )
    op.execute(
        "REVOKE ALL ON FUNCTION public.wp04f_owner_notification_owner_scope(uuid) FROM PUBLIC"
    )
    op.execute(
        f"GRANT EXECUTE ON FUNCTION public.wp04f_owner_notification_owner_scope(uuid) TO {ADMIN}"
    )

    # Giữ API CRY-274 cho trade:read mà không cấp quyền đọc raw outbox.
    op.execute(
        "CREATE POLICY wp04f_legacy_alert_projection_select ON public.outbox_event "
        f"FOR SELECT TO {SCOPE_OWNER} USING ({_WORKSPACE} "
        f"AND event_type IN ({_LEGACY_ALERT_EVENT_LIST}))"
    )
    op.execute(
        f"GRANT SELECT ({_LEGACY_ALERT_COLUMNS}) ON TABLE public.outbox_event TO {SCOPE_OWNER}"
    )
    op.execute(_LEGACY_ALERT_PROJECTION_FUNCTION)
    op.execute(
        "ALTER FUNCTION public.wp04f_legacy_operational_alerts(uuid, boolean, integer) "
        f"OWNER TO {SCOPE_OWNER}"
    )
    op.execute(
        "REVOKE ALL ON FUNCTION public.wp04f_legacy_operational_alerts(uuid, boolean, integer) "
        "FROM PUBLIC"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION public.wp04f_legacy_operational_alerts(uuid, boolean, integer) "
        f"TO {ADMIN}"
    )

    op.execute(
        "CREATE POLICY owner_notification_outbox_select ON public.outbox_event "
        f"FOR SELECT TO {ADMIN} USING (event_type IN ({_EVENT_LIST}) "
        "AND public.wp04f_owner_notification_owner_scope(workspace_id))"
    )
    op.execute(f"GRANT SELECT ({_OUTBOX_COLUMNS}) ON TABLE public.outbox_event TO {ADMIN}")

    # Delivery chỉ cho Owner đang đăng nhập; không trả trạng thái hoặc membership của Owner khác.
    op.execute(f"DROP POLICY {DELIVERY_TABLE}_admin_select ON public.{DELIVERY_TABLE}")
    op.execute(
        f"CREATE POLICY {DELIVERY_TABLE}_admin_select ON public.{DELIVERY_TABLE} "
        f"FOR SELECT TO {ADMIN} USING ({_WORKSPACE} AND {_MEMBERSHIP} "
        f"AND public.wp04f_owner_notification_owner_scope(workspace_id))"
    )

    # API không cần tập người nhận; thu hồi quyền đọc recipient_count/ledger này khỏi web process.
    op.execute(f"DROP POLICY {MANIFEST_TABLE}_admin_select ON public.{MANIFEST_TABLE}")
    op.execute(f"REVOKE SELECT ON TABLE public.{MANIFEST_TABLE} FROM {ADMIN}")


def downgrade() -> None:
    """Phục hồi ACL Task1 mà không xóa event, manifest hoặc delivery history."""
    op.execute(
        "REVOKE ALL ON FUNCTION public.wp04f_legacy_operational_alerts(uuid, boolean, integer) "
        f"FROM PUBLIC, {ADMIN}"
    )
    op.execute("DROP FUNCTION public.wp04f_legacy_operational_alerts(uuid, boolean, integer)")
    op.execute("DROP POLICY wp04f_legacy_alert_projection_select ON public.outbox_event")
    op.execute(
        f"REVOKE SELECT ({_LEGACY_ALERT_COLUMNS}) ON TABLE public.outbox_event FROM {SCOPE_OWNER}"
    )
    op.execute("DROP POLICY owner_notification_outbox_select ON public.outbox_event")
    op.execute(f"REVOKE SELECT ({_OUTBOX_COLUMNS}) ON TABLE public.outbox_event FROM {ADMIN}")

    op.execute(f"DROP POLICY {DELIVERY_TABLE}_admin_select ON public.{DELIVERY_TABLE}")
    op.execute(
        f"CREATE POLICY {DELIVERY_TABLE}_admin_select ON public.{DELIVERY_TABLE} "
        f"FOR SELECT TO {ADMIN} USING ({_WORKSPACE})"
    )
    op.execute(f"GRANT SELECT ON TABLE public.{MANIFEST_TABLE} TO {ADMIN}")
    op.execute(
        f"CREATE POLICY {MANIFEST_TABLE}_admin_select ON public.{MANIFEST_TABLE} "
        f"FOR SELECT TO {ADMIN} USING ({_WORKSPACE})"
    )

    op.execute(
        "REVOKE ALL ON FUNCTION public.wp04f_owner_notification_owner_scope(uuid) FROM PUBLIC, "
        f"{ADMIN}"
    )
    op.execute("DROP FUNCTION public.wp04f_owner_notification_owner_scope(uuid)")
