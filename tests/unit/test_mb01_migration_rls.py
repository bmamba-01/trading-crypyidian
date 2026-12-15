"""Kiểm định thứ tự migration MB-01 khi backfill dữ liệu nhiều workspace."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

MIGRATION = (
    Path(__file__).parents[2] / "migrations" / "versions" / "c7a90d3f8e21_bot_identity_scope.py"
)


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("mb01_migration_rls", MIGRATION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _statements(module: ModuleType, step: str, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    recorded: list[str] = []

    class RecordingOp:
        def execute(self, statement: object) -> None:
            recorded.append(" ".join(str(statement).split()))

        def f(self, name: str) -> str:
            return name

        def __getattr__(self, name: str):
            return lambda *args, **kwargs: None

    monkeypatch.setattr(module, "op", RecordingOp())
    getattr(module, step)()
    return recorded


def test_upgrade_relaxes_forced_rls_around_global_account_guard_and_bot_seed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    statements = _statements(module, "upgrade", monkeypatch)
    guard = next(
        i
        for i, statement in enumerate(statements)
        if "MB01_UNSUPPORTED_ACCOUNT_MODE_OR_STATUS" in statement
    )
    no_force_accounts = statements.index(
        'ALTER TABLE "trading_account" NO FORCE ROW LEVEL SECURITY'
    )
    force_accounts = statements.index('ALTER TABLE "trading_account" FORCE ROW LEVEL SECURITY')
    seed_bots = statements.index(
        "INSERT INTO bot_instance (id, workspace_id, trading_account_id, name, status) "
        "SELECT gen_random_uuid(), workspace_id, id, name, status FROM trading_account"
    )

    assert no_force_accounts < guard < seed_bots < force_accounts
    for table in module._ACCOUNT_COLUMNS:
        no_force = statements.index(f'ALTER TABLE "{table}" NO FORCE ROW LEVEL SECURITY')
        backfill = next(
            i
            for i, statement in enumerate(statements)
            if statement.startswith(f'UPDATE "{table}" t SET bot_id = b.id')
        )
        force = statements.index(f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY', backfill)
        assert no_force < backfill < force


def test_downgrade_reads_every_workspace_before_dropping_bot_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    statements = _statements(module, "downgrade", monkeypatch)
    guard = next(
        i
        for i, statement in enumerate(statements)
        if "MB01_DOWNGRADE_REQUIRES_EXPORT_OF_BOT_STATE" in statement
    )

    for table in ("bot_grant", "bot_instance"):
        no_force = statements.index(f'ALTER TABLE "{table}" NO FORCE ROW LEVEL SECURITY')
        force = statements.index(f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY')
        assert no_force < guard < force
