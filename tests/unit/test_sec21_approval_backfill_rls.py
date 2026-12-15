"""Kiểm định backfill SEC-21 trên các workspace có FORCE RLS."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

MIGRATION = (
    Path(__file__).parents[2] / "migrations" / "versions" / "h1b2c3d4e5f6_sec21_approval_ledger.py"
)


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sec21_migration_rls", MIGRATION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_sec21_backfills_all_workspaces_before_restoring_forced_rls(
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
            return lambda *args, **kwargs: None

    monkeypatch.setattr(module, "op", RecordingOp())
    module.upgrade()

    for table in ("approval_request", "workspace_settings_version"):
        no_force = statements.index(f"ALTER TABLE public.{table} NO FORCE ROW LEVEL SECURITY")
        backfill = next(
            i for i, statement in enumerate(statements) if f"UPDATE public.{table}" in statement
        )
        force = statements.index(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
        assert no_force < backfill < force
