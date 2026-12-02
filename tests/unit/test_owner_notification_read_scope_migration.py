"""Unit test kiểm tra migration n7b8c9d0e1f2 (WP-04F Task 5 / CRY-483)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MIGRATION_PATH = ROOT / "migrations/versions/n7b8c9d0e1f2_wp04f_owner_notification_read_scope.py"


def _load_migration():
    spec = importlib.util.spec_from_file_location("n7b8c9d0e1f2_mig", MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_read_scope_contracts() -> None:
    mod = _load_migration()
    assert mod.revision == "n7b8c9d0e1f2"
    assert mod.down_revision == "m6a7b8c9d0e1"
    assert len(mod._ALLOWLIST_EVENTS) == 28

    src = MIGRATION_PATH.read_text(encoding="utf-8")
    # Kiểm tra helper Owner RLS, column-level GRANT trên outbox_event, delivery membership RLS,
    # thu hồi manifest khỏi admin_web, và downgrade khôi phục đủ.
    assert mod.HELPER_FN == "wp04f_is_active_owner"
    assert "CREATE FUNCTION public.{HELPER_FN}" in src
    assert "GRANT SELECT ({_OUTBOX_READ_COLUMNS}) ON TABLE public.outbox_event TO {ADMIN}" in src
    assert "GRANT SELECT ON TABLE public.outbox_event" not in src
    assert "membership_id = {_CURRENT_MEMBERSHIP}" in src
    assert "REVOKE SELECT ON TABLE public.{MANIFEST_TABLE} FROM {ADMIN}" in src
    assert "def downgrade()" in src
    assert "DROP FUNCTION public.{HELPER_FN}(uuid, uuid)" in src
