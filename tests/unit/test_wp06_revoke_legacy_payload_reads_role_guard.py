from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).parents[2]
MIGRATION = ROOT / "migrations/versions/f4b6d8e0a2c5_wp06_revoke_legacy_payload_reads.py"


def _upgrade_statements() -> list[str]:
    spec = importlib.util.spec_from_file_location("wp06_revoke_legacy_payload_reads", MIGRATION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    statements: list[str] = []
    module.op = SimpleNamespace(execute=lambda statement: statements.append(str(statement)))
    module.upgrade()
    return statements


def test_comparator_guard_allows_only_migrator_membership_direction() -> None:
    statements = _upgrade_statements()
    comparator_guard = next(
        statement for statement in statements if "WP06_MANIFEST_COMPARATOR_ROLE_UNSAFE" in statement
    )
    normalized = re.sub(r"\s+", " ", comparator_guard)

    assert "membership.roleid=r.oid OR membership.member=r.oid" in normalized
    assert re.search(
        r"AND NOT \(membership\.roleid=r\.oid AND membership\.member=\(\s*"
        r"SELECT oid FROM pg_catalog\.pg_roles WHERE rolname='crypidian_migrator'\)\)",
        normalized,
    )


def test_evaluator_guard_still_rejects_any_role_membership() -> None:
    statements = _upgrade_statements()
    migration_guard = next(
        statement for statement in statements if "WP06_EVALUATOR_ROLE_UNSAFE" in statement
    )
    normalized = re.sub(r"\s+", " ", migration_guard)
    evaluator_guard = normalized.split(
        "IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE "
        "rolname='crypidian_manifest_comparator')",
        maxsplit=1,
    )[0]

    assert "NOT EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members m" in normalized
    assert "crypidian_migrator" not in evaluator_guard


def test_upgrade_revalidates_and_reuses_preserved_comparator_policy() -> None:
    statements = _upgrade_statements()
    policy_guard = next(
        statement
        for statement in statements
        if "WP06_MANIFEST_COMPARATOR_POLICY_UNSAFE" in statement
    )
    normalized = re.sub(r"\s+", " ", policy_guard)

    assert "pg_catalog.pg_policy" in normalized
    assert "policy.polcmd = 'r'" in normalized
    assert "polpermissive" in normalized
    assert "policy.polroles = ARRAY[( SELECT oid FROM pg_catalog.pg_roles" in normalized
    assert "ALTER POLICY dataset_manifest_comparator_select" in normalized
    assert "CREATE POLICY dataset_manifest_comparator_select" in normalized
