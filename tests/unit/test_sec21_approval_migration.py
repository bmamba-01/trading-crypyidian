"""Unit tests cho SEC-21/Task1 (CRY-470): model ApprovalRequest và migration ledger."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from trading_bot.adapters.database.models.entities import ApprovalRequest

MIGRATION_PATH = (
    Path(__file__).resolve().parents[2]
    / "migrations"
    / "versions"
    / "h1b2c3d4e5f6_sec21_approval_ledger.py"
)


def test_approval_request_model_has_sec21_columns_and_constraints() -> None:
    cols = set(ApprovalRequest.__table__.columns.keys())
    expected = {
        "id",
        "workspace_id",
        "bot_id",
        "trading_account_id",
        "action",
        "environment",
        "subject_type",
        "subject_id",
        "subject_version_id",
        "base_version_id",
        "expected_revision",
        "canonical_payload",
        "payload_hash",
        "schema_version",
        "required_approvals",
        "requested_by",
        "requested_by_user_id",
        "decided_by",
        "decided_by_user_id",
        "status",
        "reason",
        "decision_reason",
        "decided_at",
        "expires_at",
        "consumed_at",
        "created_at",
    }
    assert expected <= cols
    assert ApprovalRequest.__table__.columns["status"].type.length == 24
    constraint_names = {c.name for c in ApprovalRequest.__table__.constraints if c.name}
    assert "ck_approval_request_no_self_approval" in constraint_names
    assert "ck_approval_request_no_self_approval_user" in constraint_names
    assert "ck_approval_request_required_approvals_one" in constraint_names
    assert "ck_approval_request_consumed_consistent" in constraint_names
    assert "ck_approval_request_status_valid" in constraint_names


def test_sec21_migration_chain_and_safety_guards() -> None:
    assert MIGRATION_PATH.exists(), f"Thiếu migration {MIGRATION_PATH}"
    spec = importlib.util.spec_from_file_location("sec21_mig", MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.revision == "h1b2c3d4e5f6"
    assert module.down_revision == "g1a2b3c4d5e6"

    src = MIGRATION_PATH.read_text(encoding="utf-8")
    assert "LEGACY_UNBOUND" in src
    assert "STALE" in src
    assert "sec21_guard_approval_request_mutation" in src
    assert "SEC21_APPROVAL_DELETE_FORBIDDEN" in src
    assert "SEC21_DOWNGRADE_FORBIDDEN_BOUND_LEDGER" in src
    assert "REVOKE DELETE ON TABLE public.{TABLE}" in src
