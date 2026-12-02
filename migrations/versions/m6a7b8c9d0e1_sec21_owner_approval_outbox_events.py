"""WP-04F Task 4 (CRY-482): Cấp quyền outbox cho các transition SEC-21.

Outbox lưu cả event lịch sử approval; worker chỉ gửi 5 event có trong push allowlist,
trong khi `cancelled` và `expired` được giữ lại để Owner xem lịch sử.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "m6a7b8c9d0e1"
down_revision: str | Sequence[str] | None = "l5f6a7b8c9d0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

WORKER = "crypidian_signal_worker"
_WORKSPACE = "workspace_id = NULLIF(pg_catalog.current_setting('app.workspace_id', true), '')::uuid"

_PREVIOUS_EVENT_TYPES = (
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
)

_APPROVAL_EVENT_TYPES = (
    "approval.requested",
    "approval.approved",
    "approval.rejected",
    "approval.stale",
    "approval.consumed",
    "approval.cancelled",
    "approval.expired",
)


def _scope_sql(event_types: tuple[str, ...]) -> str:
    event_list = ", ".join(f"'{event}'" for event in event_types)
    return f"{_WORKSPACE} AND event_type IN ({event_list})"


def _replace_worker_policies(event_types: tuple[str, ...]) -> None:
    scope = _scope_sql(event_types)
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


def upgrade() -> None:
    _replace_worker_policies((*_PREVIOUS_EVENT_TYPES, *_APPROVAL_EVENT_TYPES))


def downgrade() -> None:
    _replace_worker_policies(_PREVIOUS_EVENT_TYPES)
