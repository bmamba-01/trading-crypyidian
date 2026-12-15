"""MB-04 kiểm guard rollback của max_open_risk_fraction trong profile tài khoản."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).parents[2]
VERSIONS = ROOT / "migrations" / "versions"


def _module() -> ModuleType:
    path = next(VERSIONS.glob("b7e9d1a3c5f8_*.py"))
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_downgrade_refuses_to_drop_custom_account_risk_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    statements: list[str] = []

    class Op:
        def execute(self, statement: Any) -> None:
            statements.append(" ".join(str(statement).split()))

        def drop_constraint(self, name: str, table: str, **kwargs: Any) -> None:
            statements.append(f"DROP CONSTRAINT {table}.{name} {kwargs}")

        def drop_column(self, table: str, name: str) -> None:
            statements.append(f"DROP COLUMN {table}.{name}")

    module = _module()
    monkeypatch.setattr(module, "op", Op())
    module.downgrade()

    sql = "\n".join(statements)
    assert "MB04_DOWNGRADE_GUARD_CUSTOM_ACCOUNT_CAPS_EXIST" in sql
    assert "max_open_risk_fraction <> 1.0" in sql
