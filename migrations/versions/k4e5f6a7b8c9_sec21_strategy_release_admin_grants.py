"""SEC-21/Task5 (CRY-474): Cấp quyền INSERT/UPDATE strategy_release cho admin-web.

Trước đây ``crypidian_admin_web`` và ``crypidian_admin_web_safe`` chỉ có ``SELECT``
trên bảng ``strategy_release``, khiến ``StrategyReleaseAdminService`` (``publish_release`` /
``retire_release`` dùng ``SELECT ... FOR UPDATE`` và ``UPDATE``/``INSERT``) bị
``InsufficientPrivilege`` khi chạy thật trên PostgreSQL. Migration này cấp đúng
``SELECT, INSERT, UPDATE`` (không cấp ``DELETE``) dưới RLS ``workspace_isolation``.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "k4e5f6a7b8c9"
down_revision: str | None = "j3d4e5f6a7b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crypidian_admin_web') THEN
                GRANT SELECT, INSERT, UPDATE ON TABLE public.strategy_release
                    TO crypidian_admin_web;
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crypidian_admin_web_safe') THEN
                GRANT SELECT, INSERT, UPDATE ON TABLE public.strategy_release
                    TO crypidian_admin_web_safe;
            END IF;
        END $$;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crypidian_admin_web') THEN
                REVOKE INSERT, UPDATE ON TABLE public.strategy_release
                    FROM crypidian_admin_web;
                GRANT SELECT ON TABLE public.strategy_release TO crypidian_admin_web;
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'crypidian_admin_web_safe') THEN
                REVOKE INSERT, UPDATE ON TABLE public.strategy_release
                    FROM crypidian_admin_web_safe;
                GRANT SELECT ON TABLE public.strategy_release TO crypidian_admin_web_safe;
            END IF;
        END $$;
        """
    )
