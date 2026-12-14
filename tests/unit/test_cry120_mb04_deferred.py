"""Unit test cho CRY-120 (MB-04/deferred): expression index idempotency_key trên risk_decision."""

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
    ROOT / "migrations" / "versions" / "6e1a4c3d9f20_mb04_risk_decision_idempotency_index.py"
)


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("mb04_deferred_index_migration", MIGRATION)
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


def test_risk_decision_idempotency_index_migration(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration()
    assert module.revision == "6e1a4c3d9f20"
    assert module.down_revision == "5d0f3b2c8e19"
    alembic_cfg = Config(str(ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(ROOT / "migrations"))
    assert ScriptDirectory.from_config(alembic_cfg).get_heads() == ["7a2b4c6d8e0f"]

    up = " ".join(_statements(module, "upgrade", monkeypatch))
    assert "CREATE INDEX IF NOT EXISTS ix_risk_decision_idempotency_key" in up
    assert "payload ->> 'idempotency_key'" in up
    assert "WHERE payload ? 'idempotency_key'" in up

    down = " ".join(_statements(module, "downgrade", monkeypatch))
    assert "DROP INDEX IF EXISTS public.ix_risk_decision_idempotency_key" in down
