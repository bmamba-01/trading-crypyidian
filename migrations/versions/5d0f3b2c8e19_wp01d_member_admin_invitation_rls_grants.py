"""WP-01D: bật RLS và cấp quyền tối thiểu trên user_invitation và role_binding.

Migration e1f3a5b7c9d1 tạo bảng `user_invitation` nhưng chưa bật RLS và chưa cấp quyền cho
`crypidian_admin_web`; đồng thời `f4d6b8c0e2a5` chỉ cấp `SELECT, INSERT` trên `role_binding`,
thiếu `DELETE` để `update_member_role` thay thế vai trò thành viên trong cùng workspace.

Revision ID: 5d0f3b2c8e19
Revises: 4c9e2a1b7d08
Create Date: 2026-12-14 13:45:00.000000
"""

from __future__ import annotations

from alembic import op

revision = "5d0f3b2c8e19"
down_revision = "4c9e2a1b7d08"
branch_labels = None
depends_on = None

ADMIN = "crypidian_admin_web"
_WORKSPACE_PREDICATE = (
    "workspace_id = NULLIF(pg_catalog.current_setting('app.workspace_id', true), '')::uuid"
)


def upgrade() -> None:
    """Bật RLS trên user_invitation và cấp đúng quyền tối thiểu cho quản trị thành viên."""
    op.execute("ALTER TABLE public.user_invitation ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.user_invitation FORCE ROW LEVEL SECURITY")
    op.execute("DROP POLICY IF EXISTS workspace_isolation ON public.user_invitation")
    op.execute(
        f"""
        CREATE POLICY workspace_isolation
        ON public.user_invitation
        TO {ADMIN}
        USING ({_WORKSPACE_PREDICATE})
        WITH CHECK ({_WORKSPACE_PREDICATE})
        """
    )
    op.execute(f"GRANT SELECT, INSERT ON TABLE public.user_invitation TO {ADMIN}")
    op.execute(f"GRANT UPDATE (status, accepted_at) ON TABLE public.user_invitation TO {ADMIN}")
    op.execute(f"GRANT UPDATE (status) ON TABLE public.user_membership TO {ADMIN}")
    op.execute(f"GRANT DELETE ON TABLE public.role_binding TO {ADMIN}")


def downgrade() -> None:
    """Thu hồi quyền quản trị mới cấp và tắt RLS trên user_invitation."""
    op.execute(f"REVOKE DELETE ON TABLE public.role_binding FROM {ADMIN}")
    op.execute(f"REVOKE UPDATE (status) ON TABLE public.user_membership FROM {ADMIN}")
    op.execute(f"REVOKE UPDATE (status, accepted_at) ON TABLE public.user_invitation FROM {ADMIN}")
    op.execute(f"REVOKE SELECT, INSERT ON TABLE public.user_invitation FROM {ADMIN}")
    op.execute("DROP POLICY IF EXISTS workspace_isolation ON public.user_invitation")
    op.execute("ALTER TABLE public.user_invitation NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.user_invitation DISABLE ROW LEVEL SECURITY")
