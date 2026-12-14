from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).parents[2]
MIGRATION = ROOT / "migrations/versions/a9c7e5f3d1b2_merge_wp06_wp07_heads.py"


def test_merge_downgrade_restores_predecessor_least_privilege_function_owners() -> None:
    spec = importlib.util.spec_from_file_location("merge_wp06_wp07_heads", MIGRATION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    statements: list[str] = []
    module.op = SimpleNamespace(execute=lambda sql: statements.append(str(sql)))

    module.downgrade()

    sql = "\n".join(statements)
    assert (
        "ALTER FUNCTION public.wp06_learning_incident_guard() "
        "OWNER TO crypidian_learning_incident_guard"
    ) in sql
    assert (
        "ALTER FUNCTION public.wp06_require_shadow_exact_source_scope() OWNER TO crypidian_migrator"
    ) in sql
    for signature in (
        "public.wp06_lock_learning_incident_scope(uuid,uuid)",
        "public.wp06_learning_incident_eligible_target(uuid,uuid)",
    ):
        assert f"ALTER FUNCTION {signature} OWNER TO crypidian_learning_incident_guard" in sql
    assert "OWNER TO crypidian_admin" not in sql


def test_merge_downgrade_preserves_incident_guard_privileges_from_parent_revision() -> None:
    spec = importlib.util.spec_from_file_location("merge_wp06_wp07_heads", MIGRATION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    statements: list[str] = []
    module.op = SimpleNamespace(execute=lambda sql: statements.append(str(sql)))

    module.downgrade()

    sql = "\n".join(statements)
    assert "REVOKE USAGE ON SCHEMA public FROM crypidian_learning_incident_guard" not in sql
    assert "REVOKE SELECT ON TABLE public.learning_retrain_proposal " not in sql
    assert (
        "REVOKE EXECUTE ON FUNCTION public.wp06_lock_learning_incident_scope(uuid,uuid) "
        "FROM crypidian_learning_incident_guard"
    ) not in sql
    assert "DROP ROLE IF EXISTS crypidian_learning_incident_guard" not in sql
