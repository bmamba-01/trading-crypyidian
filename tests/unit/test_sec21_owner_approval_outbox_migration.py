"""Kiểm tra allowlist approval trong migration worker Telegram (CRY-482)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
MIGRATION_PATH = ROOT / "migrations/versions/m6a7b8c9d0e1_sec21_owner_approval_outbox_events.py"


def _load_migration():
    spec = importlib.util.spec_from_file_location("sec21_owner_outbox_migration", MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_extends_only_workspace_scoped_worker_outbox_policies() -> None:
    module = _load_migration()
    statements: list[str] = []

    with patch.object(module.op, "execute", side_effect=statements.append):
        module.upgrade()

    assert module.revision == "m6a7b8c9d0e1"
    assert module.down_revision == "l5f6a7b8c9d0"
    assert len(statements) == 4
    policies = "\n".join(statements)
    for event_type in module._APPROVAL_EVENT_TYPES:
        assert f"'{event_type}'" in policies
    assert "app.workspace_id" in policies
    assert "TO crypidian_signal_worker" in policies
    assert "FOR UPDATE" in policies
    assert "GRANT" not in policies
    assert "crypidian_admin_web" not in policies


def test_downgrade_restores_previous_allowlist_without_revoking_history() -> None:
    module = _load_migration()
    statements: list[str] = []

    with patch.object(module.op, "execute", side_effect=statements.append):
        module.downgrade()

    policies = "\n".join(statements)
    for event_type in module._PREVIOUS_EVENT_TYPES:
        assert f"'{event_type}'" in policies
    for event_type in module._APPROVAL_EVENT_TYPES:
        assert f"'{event_type}'" not in policies
