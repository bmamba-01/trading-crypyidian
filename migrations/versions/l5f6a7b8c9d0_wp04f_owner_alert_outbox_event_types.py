"""WP-04F Task 3 (CRY-481): Mở rộng allowlist event_type trên outbox_event cho signal-worker.

Bổ sung 7 event vận hành/cấu hình có hiệu lực (settings, risk appetite, capacity breach,
strategy release, watchlist/universe) vào RLS policy ``operational_alert_outbox_select``
và ``operational_alert_outbox_update`` của ``crypidian_signal_worker``.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "l5f6a7b8c9d0"
down_revision: str | Sequence[str] | None = "k4e5f6a7b8c9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

WORKER = "crypidian_signal_worker"
_WORKSPACE = "workspace_id = NULLIF(pg_catalog.current_setting('app.workspace_id', true), '')::uuid"

_OLD_EVENT_TYPES = (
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

_NEW_EVENT_TYPES = (
    *_OLD_EVENT_TYPES,
    "settings.published",
    "settings.rolled_back",
    "risk.capacity_breach_after_tightening",
    "risk_appetite.published",
    "strategy_release.published",
    "strategy_release.retired",
    "watchlist.version_created",
)


def _scope_sql(event_types: tuple[str, ...]) -> str:
    event_list = ", ".join(f"'{event}'" for event in event_types)
    return f"{_WORKSPACE} AND event_type IN ({event_list})"


def upgrade() -> None:
    scope = _scope_sql(_NEW_EVENT_TYPES)
    op.execute("DROP POLICY operational_alert_outbox_select ON public.outbox_event")
    op.execute("DROP POLICY operational_alert_outbox_update ON public.outbox_event")
    op.execute(
        f"CREATE POLICY operational_alert_outbox_select ON public.outbox_event FOR SELECT "
        f"TO {WORKER} USING ({scope})"
    )
    op.execute(
        f"CREATE POLICY operational_alert_outbox_update ON public.outbox_event FOR UPDATE "
        f"TO {WORKER} USING ({scope}) WITH CHECK ({scope})"
    )
    # Least-privilege SELECT cho signal-worker khi resolve/recheck Owner hợp lệ theo workspace.
    op.execute(
        f"CREATE POLICY owner_alert_membership_select ON public.user_membership FOR SELECT "
        f"TO {WORKER} USING ({_WORKSPACE})"
    )
    op.execute(
        f"GRANT SELECT (id, workspace_id, status) ON TABLE public.user_membership TO {WORKER}"
    )
    op.execute(
        f"CREATE POLICY owner_alert_role_binding_select ON public.role_binding FOR SELECT "
        f"TO {WORKER} USING ({_WORKSPACE})"
    )
    op.execute(
        f"GRANT SELECT (workspace_id, membership_id, role) ON TABLE public.role_binding TO {WORKER}"
    )


def downgrade() -> None:
    op.execute(
        f"REVOKE SELECT (workspace_id, membership_id, role) "
        f"ON TABLE public.role_binding FROM {WORKER}"
    )
    op.execute("DROP POLICY owner_alert_role_binding_select ON public.role_binding")
    op.execute(
        f"REVOKE SELECT (id, workspace_id, status) ON TABLE public.user_membership FROM {WORKER}"
    )
    op.execute("DROP POLICY owner_alert_membership_select ON public.user_membership")
    scope = _scope_sql(_OLD_EVENT_TYPES)
    op.execute("DROP POLICY operational_alert_outbox_select ON public.outbox_event")
    op.execute("DROP POLICY operational_alert_outbox_update ON public.outbox_event")
    op.execute(
        f"CREATE POLICY operational_alert_outbox_select ON public.outbox_event FOR SELECT "
        f"TO {WORKER} USING ({scope})"
    )
    op.execute(
        f"CREATE POLICY operational_alert_outbox_update ON public.outbox_event FOR UPDATE "
        f"TO {WORKER} USING ({scope}) WITH CHECK ({scope})"
    )
