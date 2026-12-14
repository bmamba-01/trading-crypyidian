from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).parents[2]
MIGRATION = ROOT / "migrations/versions/d9f1c3a5b7e9_wp06_scoring_seed_function_hardening.py"


def test_downgrade_refuses_to_rewind_version_while_scoped_definers_remain() -> None:
    spec = importlib.util.spec_from_file_location("wp06_scoring_seed_function_hardening", MIGRATION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    statements: list[str] = []
    module.op = SimpleNamespace(execute=lambda sql: statements.append(str(sql)))

    with pytest.raises(RuntimeError, match="WP06_SCORING_SEED_DOWNGRADE_UNSUPPORTED"):
        module.downgrade()

    sql = "\n".join(statements)
    assert "OWNER TO crypidian_admin" not in sql
    assert "REVOKE SELECT ON TABLE" not in sql
    assert "REVOKE EXECUTE ON FUNCTION" not in sql
    assert "DROP ROLE" not in sql
