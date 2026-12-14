from __future__ import annotations

import importlib.util
from io import StringIO
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations


def test_downgrade_does_not_transfer_comparator_function_to_admin() -> None:
    migration_path = (
        Path(__file__).parents[2]
        / "migrations/versions/f4b6d8e0a2c5_wp06_revoke_legacy_payload_reads.py"
    )
    spec = importlib.util.spec_from_file_location(
        "wp06_revoke_legacy_payload_reads", migration_path
    )
    assert spec is not None
    assert spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output}
    )
    with Operations.context(context):
        migration.downgrade()

    sql = output.getvalue()
    assert "OWNER TO crypidian_admin" not in sql
    assert "CREATE POLICY learning_evaluation_report_trainer_select" in sql
    assert "CREATE POLICY learning_evaluation_report_trainer_insert" in sql
    assert "DROP POLICY dataset_manifest_comparator_select" not in sql
    assert "DROP ROLE crypidian_manifest_comparator" not in sql
    assert "SET LOCAL ROLE crypidian_manifest_comparator" in sql
    assert "DROP FUNCTION public.wp06_manifest_payload_matches(uuid, text, text)" in sql
