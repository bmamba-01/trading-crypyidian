"""WP-04F: đồng bộ projection cảnh báo cũ với retry theo Owner mà không mở rộng dữ liệu đọc."""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "o1b2c3d4e5f6"
down_revision: str | Sequence[str] | None = "o8c9d0e1f2a3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCOPE_OWNER = "crypidian_admin_report_scope_owner"
DELIVERY_TABLE = "owner_notification_delivery"
MANIFEST_TABLE = "owner_notification_recipient_manifest"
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
_LEGACY_ALERT_EVENT_LIST = ", ".join(f"'{event_type}'" for event_type in _LEGACY_ALERT_EVENT_TYPES)
_OWNER_DELIVERY_COLUMNS = (
    "workspace_id, outbox_event_id, membership_id, state, attempts, completed_at, last_error_code"
)
_MANIFEST_COLUMNS = "workspace_id, id, outbox_event_id"
_DELIVERY_POLICY = "wp04f_legacy_owner_delivery_projection_select"
_MANIFEST_POLICY = "wp04f_legacy_owner_manifest_projection_select"
_OWNER_EVENT_POLICY = "wp04f_owner_notification_event_projection_select"

_OWNER_SCOPE_FUNCTION = """
CREATE FUNCTION public.wp04f_owner_notification_owner_scope(target_workspace_id uuid)
RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public
SET row_security = on
AS $function$
    SELECT target_workspace_id IS NOT NULL
       AND target_workspace_id = NULLIF(
               pg_catalog.current_setting('app.workspace_id', true), ''
           )::uuid
       AND EXISTS (
           SELECT 1
           FROM public.user_membership AS member
           JOIN public.role_binding AS binding
             ON binding.workspace_id = member.workspace_id
            AND binding.membership_id = member.id
           WHERE member.workspace_id = target_workspace_id
             AND member.id = NULLIF(
                     pg_catalog.current_setting('app.membership_id', true), ''
                 )::uuid
             AND member.status = 'ACTIVE'
             AND pg_catalog.lower(binding.role) = 'owner'
       )
$function$
"""

_OWNER_NOTIFICATION_EVENT_TYPES = (
    *_LEGACY_ALERT_EVENT_TYPES,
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
_OWNER_NOTIFICATION_EVENT_LIST = ", ".join(
    f"'{event_type}'" for event_type in _OWNER_NOTIFICATION_EVENT_TYPES
)

_OWNER_DELIVERY_STATUS_FUNCTION = """
CREATE OR REPLACE FUNCTION public.wp04f_owner_notification_delivery_status(
    target_workspace_id uuid,
    target_membership_id uuid,
    target_event_id uuid
)
RETURNS TABLE (
    delivery_state text,
    delivery_attempts integer,
    delivery_completed_at timestamp with time zone,
    delivery_last_error_code text
)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public
SET row_security = on
AS $function$
    SELECT d.state::text, d.attempts, d.completed_at, d.last_error_code::text
    FROM public.owner_notification_delivery AS d
    WHERE target_workspace_id = NULLIF(
              pg_catalog.current_setting('app.workspace_id', true), ''
          )::uuid
      AND target_membership_id = NULLIF(
              pg_catalog.current_setting('app.membership_id', true), ''
          )::uuid
      AND target_event_id IS NOT NULL
      AND public.wp04f_owner_notification_owner_scope(target_workspace_id)
      AND d.workspace_id = target_workspace_id
      AND d.membership_id = target_membership_id
      AND d.outbox_event_id = target_event_id
$function$
"""

_OWNER_NOTIFICATION_EVENT_PROJECTION_FUNCTION = f"""
CREATE OR REPLACE FUNCTION public.wp04f_owner_notification_event_projection(
    target_workspace_id uuid,
    target_membership_id uuid,
    target_event_id uuid
)
RETURNS TABLE (
    event_id uuid,
    event_type text,
    aggregate_type text,
    aggregate_id uuid,
    occurred_at timestamp with time zone,
    created_at timestamp with time zone,
    payload jsonb
)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public
SET row_security = on
AS $function$
    SELECT e.id,
           e.event_type::text,
           e.aggregate_type::text,
           e.aggregate_id,
           e.occurred_at,
           e.created_at,
           pg_catalog.jsonb_strip_nulls(pg_catalog.jsonb_build_object(
               'reason', CASE
                   WHEN pg_catalog.jsonb_typeof(e.payload -> 'reason') = 'string'
                   THEN pg_catalog.to_jsonb(pg_catalog.left(e.payload ->> 'reason', 500)) END,
               'action', CASE
                   WHEN pg_catalog.jsonb_typeof(e.payload -> 'action') = 'string'
                   THEN pg_catalog.to_jsonb(pg_catalog.left(e.payload ->> 'action', 80)) END,
               'status', CASE
                   WHEN pg_catalog.jsonb_typeof(e.payload -> 'status') = 'string'
                   THEN pg_catalog.to_jsonb(pg_catalog.left(e.payload ->> 'status', 40)) END,
               'environment', CASE
                   WHEN pg_catalog.jsonb_typeof(e.payload -> 'environment') = 'string'
                   THEN pg_catalog.to_jsonb(pg_catalog.left(e.payload ->> 'environment', 40)) END,
               'subject_type', CASE
                   WHEN pg_catalog.jsonb_typeof(e.payload -> 'subject_type') = 'string'
                   THEN pg_catalog.to_jsonb(pg_catalog.left(e.payload ->> 'subject_type', 80)) END,
               'subject_id', CASE
                   WHEN pg_catalog.jsonb_typeof(e.payload -> 'subject_id') = 'string'
                   THEN pg_catalog.to_jsonb(pg_catalog.left(e.payload ->> 'subject_id', 128)) END,
               'approval_id', CASE
                   WHEN pg_catalog.jsonb_typeof(e.payload -> 'approval_id') = 'string'
                   THEN pg_catalog.to_jsonb(pg_catalog.left(e.payload ->> 'approval_id', 128)) END,
               'release_id', CASE
                   WHEN pg_catalog.jsonb_typeof(e.payload -> 'release_id') = 'string'
                   THEN pg_catalog.to_jsonb(pg_catalog.left(e.payload ->> 'release_id', 128)) END,
               'version', CASE
                   WHEN pg_catalog.jsonb_typeof(e.payload -> 'version') = 'string'
                   THEN pg_catalog.to_jsonb(pg_catalog.left(e.payload ->> 'version', 80)) END,
               'symbol_count', CASE
                   WHEN pg_catalog.jsonb_typeof(e.payload -> 'symbol_count') = 'number'
                   THEN e.payload -> 'symbol_count' END,
               'entry_state', CASE
                   WHEN pg_catalog.jsonb_typeof(e.payload -> 'entry_state') = 'string'
                   THEN pg_catalog.to_jsonb(pg_catalog.left(e.payload ->> 'entry_state', 40)) END,
               'kill_state', CASE
                   WHEN pg_catalog.jsonb_typeof(e.payload -> 'kill_state') = 'string'
                   THEN pg_catalog.to_jsonb(pg_catalog.left(e.payload ->> 'kill_state', 40)) END,
               'reason_code', CASE
                   WHEN pg_catalog.jsonb_typeof(e.payload -> 'reason_code') = 'string'
                   THEN pg_catalog.to_jsonb(pg_catalog.left(e.payload ->> 'reason_code', 100)) END,
               'bot_id', CASE
                   WHEN pg_catalog.jsonb_typeof(e.payload -> 'bot_id') = 'string'
                   THEN pg_catalog.to_jsonb(pg_catalog.left(e.payload ->> 'bot_id', 128)) END,
               'operation_id', CASE
                   WHEN pg_catalog.jsonb_typeof(e.payload -> 'operation_id') = 'string'
                   THEN pg_catalog.to_jsonb(pg_catalog.left(e.payload ->> 'operation_id', 128)) END,
               'target_count', CASE
                   WHEN pg_catalog.jsonb_typeof(e.payload -> 'target_count') = 'number'
                   THEN e.payload -> 'target_count' END,
               'mode', CASE
                   WHEN pg_catalog.jsonb_typeof(e.payload -> 'mode') = 'string'
                   THEN pg_catalog.to_jsonb(pg_catalog.left(e.payload ->> 'mode', 40)) END
           ))
    FROM public.outbox_event AS e
    WHERE target_workspace_id = NULLIF(
              pg_catalog.current_setting('app.workspace_id', true), ''
          )::uuid
      AND target_membership_id = NULLIF(
              pg_catalog.current_setting('app.membership_id', true), ''
          )::uuid
      AND target_event_id IS NOT NULL
      AND public.wp04f_owner_notification_owner_scope(target_workspace_id)
      AND e.workspace_id = target_workspace_id
      AND e.id = target_event_id
      AND e.event_type IN ({_OWNER_NOTIFICATION_EVENT_LIST})
$function$
"""

_LEGACY_ALERT_PROJECTION_FUNCTION = f"""
CREATE OR REPLACE FUNCTION public.wp04f_legacy_operational_alerts(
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
           CASE WHEN manifest.id IS NOT NULL THEN owner_delivery.attempts ELSE e.attempts END,
           CASE WHEN manifest.id IS NOT NULL
                THEN owner_delivery.last_error_code
                ELSE e.last_error_code::text
           END,
           e.created_at,
           e.available_at,
           e.completed_at
    FROM public.outbox_event AS e
    LEFT JOIN public.owner_notification_recipient_manifest AS manifest
      ON manifest.workspace_id = e.workspace_id AND manifest.outbox_event_id = e.id
    LEFT JOIN LATERAL (
        SELECT COALESCE(SUM(d.attempts), 0)::integer AS attempts,
               CASE
                   WHEN COUNT(DISTINCT d.last_error_code)
                        FILTER (WHERE d.last_error_code IS NOT NULL) > 1
                   THEN 'MULTIPLE_RECIPIENT_ERRORS'
                   ELSE MIN(d.last_error_code)
               END AS last_error_code
        FROM public.owner_notification_delivery AS d
        WHERE d.workspace_id = target_workspace_id AND d.outbox_event_id = e.id
    ) AS owner_delivery ON true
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
    """Tách quyền đọc Owner khỏi ledger thô và giới hạn projection legacy theo workspace."""
    op.execute(_OWNER_SCOPE_FUNCTION)
    op.execute(
        f"ALTER FUNCTION public.wp04f_owner_notification_owner_scope(uuid) OWNER TO {SCOPE_OWNER}"
    )
    op.execute(
        "REVOKE ALL ON FUNCTION public.wp04f_owner_notification_owner_scope(uuid) FROM PUBLIC"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION public.wp04f_owner_notification_owner_scope(uuid) "
        f"TO {SCOPE_OWNER}"
    )
    op.execute("REVOKE SELECT ON TABLE public.owner_notification_delivery FROM crypidian_admin_web")
    op.execute(
        f"GRANT SELECT ({_OWNER_DELIVERY_COLUMNS}) "
        f"ON TABLE public.{DELIVERY_TABLE} TO {SCOPE_OWNER}"
    )
    op.execute(f"DROP POLICY IF EXISTS {_DELIVERY_POLICY} ON public.{DELIVERY_TABLE}")
    op.execute(
        f"CREATE POLICY {_DELIVERY_POLICY} ON public.{DELIVERY_TABLE} "
        f"FOR SELECT TO {SCOPE_OWNER} USING (workspace_id = NULLIF("
        "pg_catalog.current_setting('app.workspace_id', true), '')::uuid)"
    )
    op.execute(f"DROP POLICY IF EXISTS {_MANIFEST_POLICY} ON public.{MANIFEST_TABLE}")
    op.execute(
        f"CREATE POLICY {_MANIFEST_POLICY} ON public.{MANIFEST_TABLE} "
        f"FOR SELECT TO {SCOPE_OWNER} USING (workspace_id = NULLIF("
        "pg_catalog.current_setting('app.workspace_id', true), '')::uuid)"
    )
    op.execute(
        f"GRANT SELECT ({_MANIFEST_COLUMNS}) ON TABLE public.{MANIFEST_TABLE} TO {SCOPE_OWNER}"
    )
    op.execute(
        "GRANT SELECT (id, workspace_id, event_type, aggregate_type, aggregate_id, occurred_at, "
        "created_at, payload, status, attempts, last_error_code, available_at, completed_at) "
        f"ON TABLE public.outbox_event TO {SCOPE_OWNER}"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION public.wp04f_owner_notification_owner_scope(uuid) "
        f"TO {SCOPE_OWNER}"
    )
    op.execute(f"DROP POLICY IF EXISTS {_OWNER_EVENT_POLICY} ON public.outbox_event")
    op.execute(
        f"CREATE POLICY {_OWNER_EVENT_POLICY} ON public.outbox_event "
        f"FOR SELECT TO {SCOPE_OWNER} USING (workspace_id = NULLIF("
        "pg_catalog.current_setting('app.workspace_id', true), '')::uuid "
        f"AND event_type IN ({_OWNER_NOTIFICATION_EVENT_LIST}))"
    )
    op.execute("REVOKE SELECT (payload) ON TABLE public.outbox_event FROM crypidian_admin_web")
    op.execute(_OWNER_NOTIFICATION_EVENT_PROJECTION_FUNCTION)
    op.execute(
        "ALTER FUNCTION public.wp04f_owner_notification_event_projection(uuid, uuid, uuid) "
        f"OWNER TO {SCOPE_OWNER}"
    )
    op.execute(
        "REVOKE ALL ON FUNCTION public.wp04f_owner_notification_event_projection(uuid, uuid, uuid) "
        "FROM PUBLIC"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION "
        "public.wp04f_owner_notification_event_projection(uuid, uuid, uuid) "
        "TO crypidian_admin_web"
    )
    op.execute(_OWNER_DELIVERY_STATUS_FUNCTION)
    op.execute(
        "ALTER FUNCTION public.wp04f_owner_notification_delivery_status(uuid, uuid, uuid) "
        f"OWNER TO {SCOPE_OWNER}"
    )
    op.execute(
        "REVOKE ALL ON FUNCTION public.wp04f_owner_notification_delivery_status(uuid, uuid, uuid) "
        "FROM PUBLIC"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION "
        "public.wp04f_owner_notification_delivery_status(uuid, uuid, uuid) "
        "TO crypidian_admin_web"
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
        "TO crypidian_admin_web"
    )


def downgrade() -> None:
    """Khôi phục grants của dev trước projection và xóa helper chỉ thuộc migration này."""
    # Bảng FORCE RLS khiến migration owner nhìn thấy 0 hàng nếu GUC workspace trống.
    # Bỏ FORCE tạm trong cùng transaction để guard đếm evidence toàn cục fail-closed.
    op.execute("ALTER TABLE public.owner_notification_delivery NO FORCE ROW LEVEL SECURITY")
    op.execute(
        "ALTER TABLE public.owner_notification_recipient_manifest NO FORCE ROW LEVEL SECURITY"
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.owner_notification_delivery)
               OR EXISTS (SELECT 1 FROM public.owner_notification_recipient_manifest) THEN
                RAISE EXCEPTION 'WP04F_DOWNGRADE_BLOCKED_EVIDENCE_PRESENT';
            END IF;
        END
        $$;
        """
    )
    op.execute("ALTER TABLE public.owner_notification_delivery FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.owner_notification_recipient_manifest FORCE ROW LEVEL SECURITY")
    op.execute(
        "REVOKE ALL ON FUNCTION public.wp04f_legacy_operational_alerts(uuid, boolean, integer) "
        "FROM PUBLIC, crypidian_admin_web"
    )
    op.execute("DROP FUNCTION public.wp04f_legacy_operational_alerts(uuid, boolean, integer)")
    op.execute(
        "REVOKE ALL ON FUNCTION public.wp04f_owner_notification_delivery_status(uuid, uuid, uuid) "
        "FROM PUBLIC, crypidian_admin_web"
    )
    op.execute("DROP FUNCTION public.wp04f_owner_notification_delivery_status(uuid, uuid, uuid)")
    op.execute(
        "REVOKE ALL ON FUNCTION public.wp04f_owner_notification_event_projection(uuid, uuid, uuid) "
        "FROM PUBLIC, crypidian_admin_web"
    )
    op.execute("DROP FUNCTION public.wp04f_owner_notification_event_projection(uuid, uuid, uuid)")
    op.execute(
        "REVOKE EXECUTE ON FUNCTION public.wp04f_owner_notification_owner_scope(uuid) "
        f"FROM {SCOPE_OWNER}"
    )
    op.execute("DROP FUNCTION public.wp04f_owner_notification_owner_scope(uuid)")
    op.execute("GRANT SELECT (payload) ON TABLE public.outbox_event TO crypidian_admin_web")
    op.execute(
        "REVOKE SELECT (id, workspace_id, event_type, aggregate_type, aggregate_id, occurred_at, "
        "created_at, payload, status, attempts, last_error_code, available_at, completed_at) "
        f"ON TABLE public.outbox_event FROM {SCOPE_OWNER}"
    )
    op.execute(f"DROP POLICY {_OWNER_EVENT_POLICY} ON public.outbox_event")
    op.execute(f"GRANT SELECT ON TABLE public.{DELIVERY_TABLE} TO crypidian_admin_web")
    op.execute(
        f"REVOKE SELECT ({_OWNER_DELIVERY_COLUMNS}) "
        f"ON TABLE public.{DELIVERY_TABLE} FROM {SCOPE_OWNER}"
    )
    op.execute(f"DROP POLICY {_DELIVERY_POLICY} ON public.{DELIVERY_TABLE}")
    op.execute(
        f"REVOKE SELECT ({_MANIFEST_COLUMNS}) ON TABLE public.{MANIFEST_TABLE} FROM {SCOPE_OWNER}"
    )
    op.execute(f"DROP POLICY {_MANIFEST_POLICY} ON public.{MANIFEST_TABLE}")
