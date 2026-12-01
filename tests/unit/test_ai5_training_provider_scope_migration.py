"""Unit tests cho migration i2c3d4e5f6a7 (AI-5 / CRY-236): vá provider vs source_id."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MIGRATION_PATH = ROOT / "migrations/versions/i2c3d4e5f6a7_ai5_fix_training_provider_scope.py"


def _load_migration():
    spec = importlib.util.spec_from_file_location("i2c3d4e5f6a7_mig", MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_ai5_provider_scope_migration_metadata_and_patches() -> None:
    """Xác minh revision, down_revision và các patch tách source_id khỏi provider."""
    mod = _load_migration()
    assert mod.revision == "i2c3d4e5f6a7"
    assert mod.down_revision == "h1b2c3d4e5f6"
    assert len(mod.PATCHES) == 3

    up_sql = mod._patch_function_sql(forward=True)
    down_sql = mod._patch_function_sql(forward=False)
    assert "policy_row.provider IS NULL" in up_sql
    assert "pg_catalog.btrim(policy_row.provider)" in up_sql
    assert "policy_row.license_scope->>'provider' IS DISTINCT FROM policy_row.provider" in up_sql
    assert "AI5_TRAINING_PROVIDER_SCOPE_PATCH_MISMATCH_0" in up_sql
    assert "policy_row.provider <> provider" in down_sql
