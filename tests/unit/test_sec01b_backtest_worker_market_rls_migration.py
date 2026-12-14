"""Unit test kiểm tra migration SEC-01b bổ sung crypidian_backtest_worker vào RLS market."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import ModuleType

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = Path(__file__).parents[2]
MIGRATION = ROOT / "migrations" / "versions" / "4c9e2a1b7d08_sec01b_backtest_worker_market_rls.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sec01b_backtest_market_rls_migration", MIGRATION)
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


def test_backtest_market_rls_revision_chain_and_single_head() -> None:
    module = _load()
    assert module.revision == "4c9e2a1b7d08"
    assert module.down_revision == "3b8d5f2a9c14"
    alembic_cfg = Config(str(ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(ROOT / "migrations"))
    heads = ScriptDirectory.from_config(alembic_cfg).get_heads()
    assert heads == ["c4e6a8b0d2f4"]


def test_backtest_market_rls_upgrade_adds_worker_without_extra_grants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load()
    statements = _statements(module, "upgrade", monkeypatch)

    assert len(statements) == len(module.BACKTEST_MARKET_TABLES)
    assert set(module.BACKTEST_MARKET_TABLES) == {
        "market_bar",
        "market_instrument",
        "market_funding",
    }
    for table in module.BACKTEST_MARKET_TABLES:
        expected = (
            f'ALTER POLICY workspace_isolation ON public."{table}" '
            "TO crypidian_trading_runtime, crypidian_trainer_worker, "
            "crypidian_ingestion_worker, crypidian_backtest_worker"
        )
        assert expected in statements
    assert not [s for s in statements if s.startswith("GRANT") or "DROP POLICY" in s]


def test_backtest_market_rls_downgrade_restores_o8c9_roles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load()
    statements = _statements(module, "downgrade", monkeypatch)

    assert len(statements) == len(module.BACKTEST_MARKET_TABLES)
    for table in module.BACKTEST_MARKET_TABLES:
        expected = (
            f'ALTER POLICY workspace_isolation ON public."{table}" '
            "TO crypidian_trading_runtime, crypidian_trainer_worker, "
            "crypidian_ingestion_worker"
        )
        assert expected in statements
        assert "crypidian_backtest_worker" not in " ".join(statements)
