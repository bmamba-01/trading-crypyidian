"""CRY-237: kiểm tra nguồn migration cấp quyền hẹp cho quản trị thành viên/lời mời."""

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
    spec = importlib.util.spec_from_file_location("cry237_member_admin_privileges", MIGRATION)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sql(step: str, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    module = _load()
    recorded: list[str] = []
    monkeypatch.setattr(module.op, "execute", lambda stmt: recorded.append(str(stmt)))
    getattr(module, step)()
    return [re.sub(r"\s+", " ", item).strip() for item in recorded]


def test_revision_chain_and_single_head() -> None:
    module = _load()
    assert module.revision == "5d0f3b2c8e19"
    assert module.down_revision == "4c9e2a1b7d08"
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    assert ScriptDirectory.from_config(cfg).get_heads() == ["c4e6a8b0d2f4"]


def test_upgrade_grants_only_least_privilege_and_enables_forced_rls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sql = "\n".join(_sql("upgrade", monkeypatch))
    assert "GRANT SELECT, INSERT ON TABLE public.user_invitation TO crypidian_admin_web" in sql
    assert (
        "GRANT UPDATE (status, accepted_at) ON TABLE public.user_invitation TO crypidian_admin_web"
        in sql
    )
    assert "ENABLE ROW LEVEL SECURITY" in sql
    assert "FORCE ROW LEVEL SECURITY" in sql
    assert "current_setting('app.workspace_id', true)" in sql
    assert "GRANT UPDATE (status) ON TABLE public.user_membership TO crypidian_admin_web" in sql
    assert "GRANT DELETE ON TABLE public.role_binding TO crypidian_admin_web" in sql
    # Không cấp DELETE trên membership/invitation, không BYPASSRLS/SUPERUSER, không cấp cho PUBLIC.
    assert "DELETE ON TABLE public.user_membership" not in sql
    assert "DELETE ON TABLE public.user_invitation" not in sql
    assert "BYPASSRLS" not in sql
    assert "SUPERUSER" not in sql
    assert "TO PUBLIC" not in sql


def test_downgrade_revokes_exactly_what_upgrade_granted(monkeypatch: pytest.MonkeyPatch) -> None:
    sql = "\n".join(_sql("downgrade", monkeypatch))
    assert "REVOKE DELETE ON TABLE public.role_binding FROM crypidian_admin_web" in sql
    assert "REVOKE UPDATE (status) ON TABLE public.user_membership FROM crypidian_admin_web" in sql
    assert "DROP POLICY IF EXISTS workspace_isolation ON public.user_invitation" in sql
    assert "DISABLE ROW LEVEL SECURITY" in sql
