from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).parents[2]
MIGRATION = ROOT / "migrations/versions/b2d4f6a8c0e3_wp06_incident_definer_owner.py"


def test_downgrade_keeps_incident_definers_on_the_scoped_nonlogin_owner() -> None:
    spec = importlib.util.spec_from_file_location("wp06_incident_definer_owner", MIGRATION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    statements: list[str] = []
    module.op = SimpleNamespace(execute=lambda sql: statements.append(str(sql)))

    module.downgrade()

    sql = "\n".join(statements)
    assert "OWNER TO crypidian_admin" not in sql
    assert f"FROM {module.GUARD}" not in sql
    assert f"DROP ROLE IF EXISTS {module.GUARD}" not in sql
    assert all(f"OWNER TO {module.GUARD}" not in statement for statement in statements)
    assert all(
        f"GRANT EXECUTE ON FUNCTION public.{function} TO crypidian_admin_web" in sql
        for function in module.OWNED_FUNCTIONS[:2]
    )
