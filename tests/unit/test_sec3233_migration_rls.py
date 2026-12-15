"""Kiểm định backfill audit nhiều workspace khi bảng ép RLS."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

MIGRATION = (
    Path(__file__).parents[2]
    / "migrations"
    / "versions"
    / "c9d1e3f5a7b4_sec32_33_audit_hash_chain.py"
)


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sec3233_migration_rls", MIGRATION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_audit_backfill_relaxes_rls_only_until_all_workspaces_are_hashed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    statements: list[str] = []

    class RecordingOp:
        def execute(self, statement: object) -> None:
            statements.append(" ".join(str(statement).split()))

        def f(self, name: str) -> str:
            return name

        def __getattr__(self, name: str):
            def record(*args, **kwargs) -> None:
                statements.append(f"{name}:{args!r}:{kwargs!r}")

            return record

    monkeypatch.setattr(module, "op", RecordingOp())
    module.upgrade()

    no_force = statements.index("ALTER TABLE public.audit_event NO FORCE ROW LEVEL SECURITY")
    backfill = next(
        i
        for i, statement in enumerate(statements)
        if "UPDATE public.audit_event" in statement and "SET" in statement
    )
    force = statements.index("ALTER TABLE public.audit_event FORCE ROW LEVEL SECURITY")
    not_null = next(
        i
        for i, statement in enumerate(statements)
        if statement.startswith("alter_column:('audit_event', 'seq'")
    )

    assert no_force < backfill < force < not_null
