"""Unit test kiểm tra migration m6a7b8c9d0e1 cho approval outbox allowlist (CRY-482)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MIGRATION_PATH = ROOT / "migrations/versions/m6a7b8c9d0e1_wp04f_approval_alert_outbox_events.py"


def _load_migration():
    spec = importlib.util.spec_from_file_location("m6a7b8c9d0e1_mig", MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_metadata_and_event_scope() -> None:
    mod = _load_migration()
    assert mod.revision == "m6a7b8c9d0e1"
    assert mod.down_revision == "l5f6a7b8c9d0"
    assert set(mod._NEW_EVENT_TYPES) == set(mod._OLD_EVENT_TYPES) | {
        "approval.requested",
        "approval.approved",
        "approval.rejected",
        "approval.stale",
        "approval.consumed",
    }
    assert "approval.cancelled" not in mod._NEW_EVENT_TYPES
    assert "approval.expired" not in mod._NEW_EVENT_TYPES
    source = MIGRATION_PATH.read_text(encoding="utf-8")
    assert "def downgrade()" in source
    assert "_OLD_EVENT_TYPES" in source
