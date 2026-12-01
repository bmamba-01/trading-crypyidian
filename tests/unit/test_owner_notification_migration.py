"""Unit tests cho WP-04F Task 1 (CRY-479): Recipient manifest, delivery ledger & migration."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from sqlalchemy import CheckConstraint

from trading_bot.adapters.database.models.telegram_entities import (
    OwnerNotificationDelivery,
    OwnerNotificationRecipientManifest,
)

ROOT = Path(__file__).resolve().parents[2]
MIGRATION_PATH = ROOT / "migrations/versions/j3d4e5f6a7b8_wp04f_owner_notification_ledger.py"


def _load_migration():
    spec = importlib.util.spec_from_file_location("j3d4e5f6a7b8_mig", MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_owner_notification_models_define_unique_fk_check_and_indexes() -> None:
    """Xác minh đầy đủ unique constraints, composite FKs, CHECKs và index claim-ready."""
    m_table = OwnerNotificationRecipientManifest.__table__
    d_table = OwnerNotificationDelivery.__table__

    # 1. Manifest: unique theo (workspace_id, outbox_event_id), composite FK chống cross-workspace
    m_uniques = {
        c.name: tuple(col.name for col in c.columns)
        for c in m_table.constraints
        if hasattr(c, "columns") and c.name and c.name.startswith("uq_")
    }
    assert m_uniques["uq_owner_notif_manifest_event"] == ("workspace_id", "outbox_event_id")
    assert m_uniques["uq_owner_notif_manifest_workspace_id"] == ("workspace_id", "id")

    m_checks = [str(c.sqltext) for c in m_table.constraints if isinstance(c, CheckConstraint)]
    assert any("recipient_count >= 0" in text for text in m_checks)

    m_fks = {
        fk.name: tuple(el.column.table.name for el in fk.elements)
        for fk in m_table.foreign_key_constraints
    }
    assert m_fks["fk_owner_notif_manifest_outbox_event"] == ("outbox_event", "outbox_event")

    # 2. Delivery ledger: unique (workspace_id, outbox_event_id, telegram_binding_id)
    d_uniques = {
        c.name: tuple(col.name for col in c.columns)
        for c in d_table.constraints
        if hasattr(c, "columns") and c.name and c.name.startswith("uq_")
    }
    assert d_uniques["uq_owner_notif_delivery_event_binding"] == (
        "workspace_id",
        "outbox_event_id",
        "telegram_binding_id",
    )

    d_fks = {
        fk.name: tuple(el.column.table.name for el in fk.elements)
        for fk in d_table.foreign_key_constraints
    }
    assert d_fks["fk_owner_notif_delivery_manifest"] == (
        "owner_notification_recipient_manifest",
        "owner_notification_recipient_manifest",
    )
    assert d_fks["fk_owner_notif_delivery_outbox_event"] == ("outbox_event", "outbox_event")
    assert d_fks["fk_owner_notif_delivery_binding"] == ("telegram_binding", "telegram_binding")
    assert d_fks["fk_owner_notif_delivery_membership"] == ("user_membership", "user_membership")

    d_checks = [str(c.sqltext) for c in d_table.constraints if isinstance(c, CheckConstraint)]
    assert any("PENDING" in text and "CANCELLED" in text for text in d_checks)
    assert any("attempts >= 0" in text for text in d_checks)
    assert any("completed_at IS NOT NULL" in text for text in d_checks)
    assert any("lease_owner IS NOT NULL" in text for text in d_checks)

    d_indexes = {idx.name: tuple(col.name for col in idx.columns) for idx in d_table.indexes}
    assert d_indexes["ix_owner_notif_delivery_claim_ready"] == (
        "workspace_id",
        "state",
        "available_at",
        "created_at",
    )


def test_owner_notification_migration_revision_rls_grants_and_fail_closed_downgrade() -> None:
    """Xác minh revision graph, FORCE RLS, column grants và fail-closed downgrade guard."""
    mod = _load_migration()
    assert mod.revision == "j3d4e5f6a7b8"
    assert mod.down_revision == "i2c3d4e5f6a7"

    source = MIGRATION_PATH.read_text(encoding="utf-8")
    assert "FORCE ROW LEVEL SECURITY" in source
    assert "REVOKE ALL ON TABLE public.{table} FROM PUBLIC, crypidian_app" in source
    assert "GRANT UPDATE ({_DELIVERY_UPDATE_COLUMNS})" in source
    assert "WP04F_DOWNGRADE_BLOCKED_EVIDENCE_PRESENT" in source
