"""Kiểm tra migration grants/RLS cho truy vấn notification Owner (WP-04F Task5)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
MIGRATION_PATH = ROOT / "migrations/versions/n7b8c9d0e1f2_wp04f_owner_notification_read_scope.py"


def _load_migration():
    spec = importlib.util.spec_from_file_location(
        "wp04f_owner_notification_read_scope", MIGRATION_PATH
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_upgrade_grants_only_allowlisted_columns_and_owner_scoped_rows() -> None:
    """Admin Web chỉ đọc event allowlist trong workspace Owner hiện tại."""
    module = _load_migration()
    statements: list[str] = []

    with patch.object(module.op, "execute", side_effect=statements.append):
        module.upgrade()

    sql = "\n".join(statements)
    assert module.revision == "n7b8c9d0e1f2"
    assert module.down_revision == "m6a7b8c9d0e1"
    assert "GRANT SELECT (workspace_id, id, event_type, aggregate_type, aggregate_id" in sql
    assert "GRANT SELECT ON TABLE public.outbox_event" not in sql
    assert "SET search_path = pg_catalog, public" in sql
    assert "SECURITY DEFINER" in sql
    assert "m.status = 'ACTIVE'" in sql
    assert "lower(r.role) = 'owner'" in sql
    assert "app.workspace_id" in sql
    assert "app.membership_id" in sql
    assert "membership_id = NULLIF" in sql
    assert "REVOKE SELECT ON TABLE public.owner_notification_recipient_manifest" in sql
    assert "FOR SELECT TO crypidian_admin_web" in sql
    for event_type in module._OWNER_NOTIFICATION_EVENT_TYPES:
        assert f"'{event_type}'" in sql
    assert "signal.decision.created" not in sql


def test_upgrade_keeps_legacy_alerts_through_a_workspace_scoped_projection() -> None:
    """API CRY-274 dùng projection giới hạn, không được khôi phục quyền đọc raw outbox."""
    module = _load_migration()
    from trading_bot.application.operational_alert_outbox import (
        LEGACY_OPERATIONAL_ALERT_EVENT_TYPES,
    )

    statements: list[str] = []

    with patch.object(module.op, "execute", side_effect=statements.append):
        module.upgrade()

    sql = "\n".join(statements)
    assert "wp04f_legacy_operational_alerts" in sql
    assert "SECURITY DEFINER" in sql
    assert (
        "target_workspace_id = NULLIF(current_setting('app.workspace_id', true), '')::uuid" in sql
    )
    assert "CREATE POLICY wp04f_legacy_alert_projection_select" in sql
    assert "TO crypidian_admin_report_scope_owner" in sql
    assert "GRANT SELECT (workspace_id, id, event_type, aggregate_type, aggregate_id" in sql
    assert "GRANT SELECT ON TABLE public.outbox_event TO crypidian_admin_web" not in sql
    assert "GRANT EXECUTE ON FUNCTION public.wp04f_legacy_operational_alerts" in sql
    assert "approval.requested" not in module._LEGACY_ALERT_EVENT_TYPES
    assert "payload jsonb" not in module._LEGACY_ALERT_PROJECTION_FUNCTION.lower()
    assert module._LEGACY_ALERT_EVENT_TYPES == LEGACY_OPERATIONAL_ALERT_EVENT_TYPES


def test_downgrade_restores_task1_admin_manifest_and_delivery_policies() -> None:
    """Rollback chỉ phục hồi ACL Task1; không xóa notification ledger."""
    module = _load_migration()
    statements: list[str] = []

    with patch.object(module.op, "execute", side_effect=statements.append):
        module.downgrade()

    sql = "\n".join(statements)
    assert "DROP POLICY owner_notification_delivery_admin_select" in sql
    assert "DROP POLICY owner_notification_outbox_select" in sql
    assert (
        "GRANT SELECT ON TABLE public.owner_notification_recipient_manifest TO crypidian_admin_web"
    ) in sql
    assert (
        "CREATE POLICY owner_notification_delivery_admin_select "
        "ON public.owner_notification_delivery "
        "FOR SELECT TO crypidian_admin_web"
    ) in sql
    assert "USING (workspace_id = NULLIF(pg_catalog.current_setting('app.workspace_id'" in sql
    assert "DROP TABLE" not in sql
    assert "DROP FUNCTION public.wp04f_legacy_operational_alerts" in sql
    assert "DROP POLICY wp04f_legacy_alert_projection_select" in sql
