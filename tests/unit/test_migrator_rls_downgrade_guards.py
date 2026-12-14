from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
MIGRATIONS = (
    "a6c8e0b2d4f7_wp06_drift_observer_scope.py",
    "b4c6d8e0f2a9_wp06_drift_guard_scope_grant.py",
    "c6e8a0b2d4f9_wp06_drift_source_rights_hash.py",
    "e7c9a1b3d5f2_wp07c_persisted_replay_bundle.py",
    "e8f0a2c4d6b8_wp06_scorer_test_receipts_reports.py",
    "f4b6d8e0a2c7_wp06_paper_performance_aggregate_sql.py",
    "f6c8e0a2b4d9_wp06_scorer_paper_entry_block.py",
)
RESTORED_TABLE_MIGRATIONS = MIGRATIONS[:3] + (MIGRATIONS[5],)


def _downgrade_statements(filename: str) -> list[str]:
    path = ROOT / "migrations/versions" / filename
    spec = importlib.util.spec_from_file_location(filename.removesuffix(".py"), path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    statements: list[str] = []

    class Operations:
        def __getattr__(self, name: str):
            return lambda *args, **kwargs: statements.append(f"{name} {args!r}")

        def execute(self, sql: str) -> None:
            statements.append(str(sql))

    module.op = Operations()
    module.downgrade()
    return statements


@pytest.mark.parametrize("filename", MIGRATIONS)
def test_downgrade_checks_all_rows_without_disabling_row_security(filename: str) -> None:
    statements = _downgrade_statements(filename)
    sql = "\n".join(statements)

    assert "row_security = off" not in sql
    guard_index = next(
        index
        for index, statement in enumerate(statements)
        if "DOWNGRADE" in statement and "RAISE EXCEPTION" in statement
    )
    assert any("NO FORCE ROW LEVEL SECURITY" in statement for statement in statements[:guard_index])

    if filename in RESTORED_TABLE_MIGRATIONS:
        assert any(
            "FORCE ROW LEVEL SECURITY" in statement for statement in statements[guard_index + 1 :]
        )
