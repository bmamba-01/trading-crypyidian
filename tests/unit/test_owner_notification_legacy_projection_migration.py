"""Kiểm tra quyền tối thiểu của projection legacy sau WP-04F review."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
MIGRATION_PATH = ROOT / "migrations/versions/o1b2c3d4e5f6_wp04f_legacy_delivery_projection.py"


def _load_migration():
    spec = importlib.util.spec_from_file_location(
        "wp04f_legacy_delivery_projection", MIGRATION_PATH
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_upgrade_uses_workspace_scoped_minimal_delivery_projection() -> None:
    module = _load_migration()
    statements: list[str] = []

    with patch.object(module.op, "execute", side_effect=statements.append):
        module.upgrade()

    sql = "\n".join(statements)
    projection = module._LEGACY_ALERT_PROJECTION_FUNCTION
    assert module.revision == "o1b2c3d4e5f6"
    assert module.down_revision == "o8c9d0e1f2a3"
    assert "CREATE FUNCTION public.wp04f_owner_notification_owner_scope" in sql
    assert "OWNER TO crypidian_admin_report_scope_owner" in sql
    assert (
        "GRANT SELECT (workspace_id, outbox_event_id, membership_id, state, attempts, "
        "completed_at, last_error_code)"
    ) in sql
    assert "GRANT SELECT (workspace_id, id, outbox_event_id)" in sql
    assert "FOR SELECT TO crypidian_admin_report_scope_owner" in sql
    assert "app.workspace_id" in sql
    assert "SUM(d.attempts)" in projection
    assert "MULTIPLE_RECIPIENT_ERRORS" in projection
    assert "owner_notification_recipient_manifest" in projection
    assert "telegram_binding_id" not in projection
    assert "membership_id" not in projection
    assert "payload jsonb" not in projection.lower()
    assert (
        "REVOKE SELECT ON TABLE public.owner_notification_delivery FROM crypidian_admin_web" in sql
    )
    assert "wp04f_owner_notification_delivery_status" in sql
    assert "wp04f_owner_notification_event_projection" in sql
    assert "REVOKE SELECT (payload) ON TABLE public.outbox_event FROM crypidian_admin_web" in sql
    event_projection = module._OWNER_NOTIFICATION_EVENT_PROJECTION_FUNCTION
    assert "jsonb_build_object" in event_projection
    for allowed_key in ("reason", "action", "status", "environment", "subject_type"):
        assert f"'{allowed_key}'" in event_projection
    for forbidden_key in ("telegram_chat_id", "raw_diff", "access_token"):
        assert f"'{forbidden_key}'" not in event_projection
    assert "GRANT EXECUTE ON FUNCTION" in sql
    assert "crypidian_admin_web" in sql
    assert "current_setting('app.membership_id'" in module._OWNER_DELIVERY_STATUS_FUNCTION
    assert "telegram_binding_id" not in module._OWNER_DELIVERY_STATUS_FUNCTION


def test_downgrade_restores_outbox_attempt_projection_without_delivery_grant() -> None:
    module = _load_migration()
    statements: list[str] = []

    with patch.object(module.op, "execute", side_effect=statements.append):
        module.downgrade()

    sql = "\n".join(statements)
    assert (
        "REVOKE SELECT (workspace_id, outbox_event_id, membership_id, state, attempts, "
        "completed_at, last_error_code)"
    ) in sql
    assert "DROP POLICY wp04f_legacy_owner_delivery_projection_select" in sql
    assert "REVOKE SELECT (workspace_id, id, outbox_event_id)" in sql
    assert "DROP POLICY wp04f_legacy_owner_manifest_projection_select" in sql
    assert "DROP FUNCTION public.wp04f_owner_notification_delivery_status(uuid, uuid, uuid)" in sql
    assert "DROP FUNCTION public.wp04f_legacy_operational_alerts(uuid, boolean, integer)" in sql
    assert "DROP FUNCTION public.wp04f_owner_notification_owner_scope(uuid)" in sql
    assert "NO FORCE ROW LEVEL SECURITY" in sql
    assert "WP04F_DOWNGRADE_BLOCKED_EVIDENCE_PRESENT" in sql
    assert "GRANT SELECT ON TABLE public.owner_notification_delivery TO crypidian_admin_web" in sql
    assert "GRANT SELECT (payload) ON TABLE public.outbox_event TO crypidian_admin_web" in sql
