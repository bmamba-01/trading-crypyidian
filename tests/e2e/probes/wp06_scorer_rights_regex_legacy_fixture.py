"""Mô phỏng định nghĩa sai đang có trên DB đã nâng migration cũ."""

from __future__ import annotations

import sys

sys.path.insert(0, "/e2e-tests/e2e/probes")
import wp06_scorer_job_source_scope_qa as scorer_qa_probe  # noqa: E402


def main() -> None:
    engine = scorer_qa_probe._engine()
    try:
        with engine.begin() as connection:
            definition = str(
                connection.exec_driver_sql(
                    "SELECT pg_catalog.pg_get_functiondef("
                    "'public.wp06_check_scorer_job_source_scope(uuid,uuid,boolean)'::regprocedure)"
                ).scalar_one()
            )
            replacements = (
                (
                    "policy_row.license_digest !~ '^[0-9a-f]{64}$'",
                    "policy_row.license_digest !~ '^[0-9a-f]64$'",
                ),
                (
                    "policy_row.license_scope_hash !~ '^[0-9a-f]{64}$'",
                    "policy_row.license_scope_hash !~ '^[0-9a-f]64$'",
                ),
            )
            for valid, legacy in replacements:
                if definition.count(valid) != 1:
                    raise AssertionError("Không tìm thấy đúng một regex SHA-256 cần mô phỏng.")
                definition = definition.replace(valid, legacy, 1)
            connection.exec_driver_sql(definition)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
