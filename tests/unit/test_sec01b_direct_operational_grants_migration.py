"""Unit test kiểm tra migration SEC-01b (o8c9d0e1f2a3): grant trực tiếp bảng vận hành."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import ModuleType

import pytest

MIGRATION = (
    Path(__file__).parents[2]
    / "migrations"
    / "versions"
    / "o8c9d0e1f2a3_sec01b_direct_operational_grants.py"
)


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sec01b_migration", MIGRATION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _statements(module: ModuleType, step: str, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    recorded: list[str] = []
    monkeypatch.setattr(module.op, "execute", lambda stmt: recorded.append(str(stmt)))
    getattr(module, step)()
    return [re.sub(r"\s+", " ", s).strip() for s in recorded]


def test_sec01b_revision_chain() -> None:
    module = _load()
    assert module.revision == "o8c9d0e1f2a3"
    assert module.down_revision == "n7b8c9d0e1f2"


def test_sec01b_upgrade_revokes_crypidian_app_and_grants_runtime_directly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load()
    statements = _statements(module, "upgrade", monkeypatch)

    assert "GRANT USAGE ON SCHEMA public TO crypidian_trading_runtime" in statements
    assert (
        "GRANT SELECT, INSERT, UPDATE ON TABLE public.outbox_event TO crypidian_trading_runtime"
        in statements
    )
    assert (
        "GRANT SELECT, INSERT ON TABLE public.consumer_receipt TO crypidian_trading_runtime"
        in statements
    )
    assert (
        "ALTER POLICY app_workspace_access ON public.outbox_event TO crypidian_trading_runtime"
        in statements
    )
    assert (
        "ALTER POLICY app_workspace_access ON public.consumer_receipt TO crypidian_trading_runtime"
        in statements
    )
    for table in module.RUNTIME_ONLY_POLICIES:
        assert (
            f'ALTER POLICY workspace_isolation ON public."{table}" TO crypidian_trading_runtime'
            in statements
        )
    for table in module.MARKET_TABLES:
        assert (
            f'ALTER POLICY workspace_isolation ON public."{table}" TO {module.MARKET_POLICY_ROLES}'
            in statements
        )
    for table in module.ALL_OPERATIONAL_TABLES:
        assert f'REVOKE ALL ON TABLE public."{table}" FROM crypidian_app' in statements

    assert "REVOKE crypidian_app FROM crypidian_trading_runtime" in statements
    assert not [s for s in statements if s.startswith("GRANT") and "crypidian_app" in s]


def test_sec01b_downgrade_restores_group_privileges_and_policies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load()
    statements = _statements(module, "downgrade", monkeypatch)

    assert "GRANT crypidian_app TO crypidian_trading_runtime" in statements
    assert (
        "GRANT SELECT, INSERT, UPDATE ON TABLE public.outbox_event TO crypidian_app" in statements
    )
    assert "GRANT SELECT, INSERT ON TABLE public.consumer_receipt TO crypidian_app" in statements
    assert "ALTER POLICY app_workspace_access ON public.outbox_event TO crypidian_app" in statements
    assert (
        "ALTER POLICY app_workspace_access ON public.consumer_receipt TO crypidian_app"
        in statements
    )
    for table in (
        *module.RUNTIME_ONLY_POLICIES,
        *module.TRAINER_ONLY_POLICIES,
        *module.MARKET_TABLES,
    ):
        assert f'ALTER POLICY workspace_isolation ON public."{table}" TO PUBLIC' in statements
    assert (
        "REVOKE SELECT, INSERT, UPDATE ON TABLE public.outbox_event FROM crypidian_trading_runtime"
        in statements
    )
    assert (
        "REVOKE SELECT, INSERT ON TABLE public.consumer_receipt FROM crypidian_trading_runtime"
        in statements
    )
