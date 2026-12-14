"""Unit test kiểm tra migration CRY-237: RLS và quyền tối thiểu cho user_invitation/role_binding."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import ModuleType

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = Path(__file__).parents[2]
MIGRATION = (
    ROOT / "migrations" / "versions" / "5d0f3b2c8e19_wp01d_member_admin_invitation_rls_grants.py"
)


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("wp01d_member_admin_migration", MIGRATION)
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


def test_member_admin_migration_single_head() -> None:
    module = _load()
    assert module.revision == "5d0f3b2c8e19"
    assert module.down_revision == "4c9e2a1b7d08"
    alembic_cfg = Config(str(ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(ROOT / "migrations"))
    assert ScriptDirectory.from_config(alembic_cfg).get_heads() == ["c4e6a8b0d2f4"]


def test_member_admin_upgrade_enables_rls_and_minimal_grants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load()
    stmts = _statements(module, "upgrade", monkeypatch)
    joined = " ".join(stmts)
    assert "ALTER TABLE public.user_invitation ENABLE ROW LEVEL SECURITY" in stmts
    assert "ALTER TABLE public.user_invitation FORCE ROW LEVEL SECURITY" in stmts
    assert "GRANT SELECT, INSERT ON TABLE public.user_invitation TO crypidian_admin_web" in stmts
    assert (
        "GRANT UPDATE (status, accepted_at) ON TABLE public.user_invitation TO crypidian_admin_web"
        in stmts
    )
    assert "GRANT UPDATE (status) ON TABLE public.user_membership TO crypidian_admin_web" in stmts
    assert "GRANT DELETE ON TABLE public.role_binding TO crypidian_admin_web" in stmts
    assert "TO crypidian_admin_web USING" in joined
    assert "crypidian_trading_runtime" not in joined


def test_member_admin_downgrade_reverses_all_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load()
    stmts = _statements(module, "downgrade", monkeypatch)
    assert "REVOKE DELETE ON TABLE public.role_binding FROM crypidian_admin_web" in stmts
    assert (
        "REVOKE UPDATE (status) ON TABLE public.user_membership FROM crypidian_admin_web" in stmts
    )
    assert (
        "REVOKE UPDATE (status, accepted_at) "
        "ON TABLE public.user_invitation FROM crypidian_admin_web" in stmts
    )
    assert "REVOKE SELECT, INSERT ON TABLE public.user_invitation FROM crypidian_admin_web" in stmts
    assert "DROP POLICY IF EXISTS workspace_isolation ON public.user_invitation" in stmts
