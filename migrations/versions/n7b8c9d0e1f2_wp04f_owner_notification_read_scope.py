"""WP-04F Task 5 (CRY-483): Quyền đọc least-privilege & RLS Owner-only cho notification API.

Thay đổi quyền của ``crypidian_admin_web``:
1. Tạo helper ``public.wp04f_is_active_owner(uuid, uuid)`` (``SECURITY DEFINER``) kiểm tra
   ``app.workspace_id`` + ``app.membership_id`` khớp thành viên ``ACTIVE`` có role ``owner``.
2. ``outbox_event``: chỉ ``GRANT SELECT`` theo cột an toàn (không cấp ``SELECT`` toàn bảng) và
   RLS policy chỉ cho phép đọc đúng 28 ``event_type`` allowlist khi session là ``OWNER`` hợp lệ.
3. ``owner_notification_delivery``: siết RLS ``SELECT`` chỉ cho đúng ``membership_id`` hiện tại
   là ``OWNER`` hợp lệ (Owner A1 không đọc được delivery của Owner A2).
4. ``owner_notification_recipient_manifest``: thu hồi ``SELECT`` trực tiếp của Admin Web
   vì API không cần đọc bảng manifest.
5. ``downgrade()`` khôi phục đầy đủ grants/policies trước đó.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "n7b8c9d0e1f2"
down_revision: str | Sequence[str] | None = "m6a7b8c9d0e1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ADMIN = "crypidian_admin_web"
ADMIN_SAFE = "crypidian_admin_web_safe"
MANIFEST_TABLE = "owner_notification_recipient_manifest"
DELIVERY_TABLE = "owner_notification_delivery"
HELPER_FN = "wp04f_is_active_owner"

_WORKSPACE = "workspace_id = NULLIF(pg_catalog.current_setting('app.workspace_id', true), '')::uuid"
_CURRENT_MEMBERSHIP = "NULLIF(pg_catalog.current_setting('app.membership_id', true), '')::uuid"

_OUTBOX_READ_COLUMNS = (
    "id, workspace_id, event_type, aggregate_type, aggregate_id, "
    "occurred_at, created_at, payload, status"
)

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
    op.execute(
        f"""
        CREATE FUNCTION public.{HELPER_FN}(
            target_workspace uuid,
            target_membership uuid
        ) RETURNS boolean
        LANGUAGE plpgsql
        STABLE
        SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        AS $$
        BEGIN
            IF target_workspace IS NULL OR target_membership IS NULL THEN
                RETURN false;
            END IF;
            IF target_workspace IS DISTINCT FROM NULLIF(
                pg_catalog.current_setting('app.workspace_id', true), ''
            )::uuid THEN
                RETURN false;
            END IF;
            IF target_membership IS DISTINCT FROM NULLIF(
                pg_catalog.current_setting('app.membership_id', true), ''
            )::uuid THEN
                RETURN false;
            END IF;
            RETURN EXISTS (
                SELECT 1
                  FROM public.user_membership AS member
                  JOIN public.role_binding AS binding
                    ON binding.workspace_id = member.workspace_id
                   AND binding.membership_id = member.id
                 WHERE member.workspace_id = target_workspace
                   AND member.id = target_membership
                   AND member.status = 'ACTIVE'
                   AND lower(binding.role) = 'owner'
            );
        END;
        $$;
        """
    )
    op.execute(f"REVOKE ALL ON FUNCTION public.{HELPER_FN}(uuid, uuid) FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION public.{HELPER_FN}(uuid, uuid) TO {ADMIN}, {ADMIN_SAFE}")

    event_list = ", ".join(f"'{item}'" for item in _ALLOWLIST_EVENTS)
    op.execute(f"GRANT SELECT ({_OUTBOX_READ_COLUMNS}) ON TABLE public.outbox_event TO {ADMIN}")
    op.execute(
        f"CREATE POLICY owner_notification_outbox_admin_select ON public.outbox_event "
        f"FOR SELECT TO {ADMIN} USING ("
        f"event_type IN ({event_list}) "
        f"AND public.{HELPER_FN}(workspace_id, {_CURRENT_MEMBERSHIP})"
        ")"
    )

    op.execute(f"DROP POLICY {DELIVERY_TABLE}_admin_select ON public.{DELIVERY_TABLE}")
    op.execute(
        f"CREATE POLICY {DELIVERY_TABLE}_admin_select ON public.{DELIVERY_TABLE} "
        f"FOR SELECT TO {ADMIN} USING ("
        f"membership_id = {_CURRENT_MEMBERSHIP} "
        f"AND public.{HELPER_FN}(workspace_id, membership_id)"
        ")"
    )

    op.execute(f"DROP POLICY {MANIFEST_TABLE}_admin_select ON public.{MANIFEST_TABLE}")
    op.execute(f"REVOKE SELECT ON TABLE public.{MANIFEST_TABLE} FROM {ADMIN}")


def downgrade() -> None:
    op.execute(f"GRANT SELECT ON TABLE public.{MANIFEST_TABLE} TO {ADMIN}")
    op.execute(
        f"CREATE POLICY {MANIFEST_TABLE}_admin_select ON public.{MANIFEST_TABLE} "
        f"FOR SELECT TO {ADMIN} USING ({_WORKSPACE})"
    )

    op.execute(f"DROP POLICY {DELIVERY_TABLE}_admin_select ON public.{DELIVERY_TABLE}")
    op.execute(
        f"CREATE POLICY {DELIVERY_TABLE}_admin_select ON public.{DELIVERY_TABLE} "
        f"FOR SELECT TO {ADMIN} USING ({_WORKSPACE})"
    )

    op.execute("DROP POLICY owner_notification_outbox_admin_select ON public.outbox_event")
    op.execute(f"REVOKE SELECT ({_OUTBOX_READ_COLUMNS}) ON TABLE public.outbox_event FROM {ADMIN}")
    op.execute(f"DROP FUNCTION public.{HELPER_FN}(uuid, uuid)")
