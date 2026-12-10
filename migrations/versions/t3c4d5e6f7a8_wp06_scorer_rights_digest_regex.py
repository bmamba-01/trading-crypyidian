"""Sửa kiểm tra SHA-256 trong scorer source-rights gate."""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "t3c4d5e6f7a8"
down_revision: str | None = "s2b3c4d5e6f7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Sửa định nghĩa đã cài mà không đổi ACL hay chủ sở hữu hàm."""
    op.execute(
        """
        DO $migration$
        DECLARE
            function_definition text;
            invalid_digest_pattern text :=
                'policy_row.license_digest !~ ''^[0-9a-f]64$''';
            invalid_scope_hash_pattern text :=
                'policy_row.license_scope_hash !~ ''^[0-9a-f]64$''';
        BEGIN
            SELECT pg_catalog.pg_get_functiondef(
                'public.wp06_check_scorer_job_source_scope(uuid,uuid,boolean)'::regprocedure
            ) INTO function_definition;
            IF function_definition IS NULL THEN
                RAISE EXCEPTION 'WP06_SCORER_SOURCE_SCOPE_FUNCTION_MISSING';
            END IF;

            IF pg_catalog.strpos(function_definition, invalid_digest_pattern) > 0
               OR pg_catalog.strpos(function_definition, invalid_scope_hash_pattern) > 0 THEN
                function_definition := pg_catalog.replace(
                    function_definition,
                    invalid_digest_pattern,
                    '(pg_catalog.length(policy_row.license_digest) <> 64 '
                    'OR policy_row.license_digest !~ ''^[0-9a-f]+$'')'
                );
                function_definition := pg_catalog.replace(
                    function_definition,
                    invalid_scope_hash_pattern,
                    '(pg_catalog.length(policy_row.license_scope_hash) <> 64 '
                    'OR policy_row.license_scope_hash !~ ''^[0-9a-f]+$'')'
                );
                IF pg_catalog.strpos(function_definition, invalid_digest_pattern) > 0
                   OR pg_catalog.strpos(function_definition, invalid_scope_hash_pattern) > 0 THEN
                    RAISE EXCEPTION 'WP06_SCORER_SOURCE_SCOPE_REGEX_REPAIR_FAILED';
                END IF;
                EXECUTE function_definition;
            END IF;
        END;
        $migration$;
        """
    )


def downgrade() -> None:
    """Giữ lại kiểm tra đã sửa khi lùi migration không đổi schema."""
