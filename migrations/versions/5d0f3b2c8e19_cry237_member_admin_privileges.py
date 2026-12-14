"""CRY-237: quyền DB tối thiểu cho quản trị thành viên và lời mời.

Code Admin Web (``members_router``/``members_web_router``) ghi ``user_invitation``,
đổi ``user_membership.status`` (thu hồi thành viên) và xóa ``role_binding`` khi đổi vai trò,
nhưng ``crypidian_admin_web`` chưa có các quyền đó (``user_invitation`` chưa có GRANT/RLS).

Migration này cấp đúng phần cần thiết, không cấp DELETE trên ``user_membership``:
- ``user_invitation``: SELECT, INSERT, UPDATE(status, accepted_at) + RLS theo workspace.
- ``user_membership``: UPDATE(status).
- ``role_binding``: DELETE.

Revision ID: 5d0f3b2c8e19
Revises: 4c9e2a1b7d08
Create Date: 2026-12-14 12:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "5d0f3b2c8e19"
down_revision: str | None = "4c9e2a1b7d08"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ADMIN = "crypidian_admin_web"
INVITATION = "user_invitation"
POLICY = "user_invitation_workspace_isolation"
_WORKSPACE = "workspace_id = NULLIF(pg_catalog.current_setting('app.workspace_id', true), '')::uuid"


def upgrade() -> None:
    """Cấp quyền hẹp và bật RLS cho bảng lời mời."""
    op.execute(f"REVOKE ALL ON TABLE public.{INVITATION} FROM PUBLIC, crypidian_app")
    op.execute(
        f"GRANT SELECT, INSERT, UPDATE (status, accepted_at) ON TABLE public.{INVITATION} "
        f"TO {ADMIN}"
    )
    op.execute(f"ALTER TABLE public.{INVITATION} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE public.{INVITATION} FORCE ROW LEVEL SECURITY")
    op.execute(f"DROP POLICY IF EXISTS {POLICY} ON public.{INVITATION}")
    op.execute(
        f"CREATE POLICY {POLICY} ON public.{INVITATION} "
        f"FOR ALL TO {ADMIN} USING ({_WORKSPACE}) WITH CHECK ({_WORKSPACE})"
    )
    op.execute(f"GRANT UPDATE (status) ON TABLE public.user_membership TO {ADMIN}")
    op.execute(f"GRANT DELETE ON TABLE public.role_binding TO {ADMIN}")


def downgrade() -> None:
    """Thu hồi đúng các quyền đã cấp; không đụng dữ liệu lời mời."""
    op.execute(f"REVOKE DELETE ON TABLE public.role_binding FROM {ADMIN}")
    op.execute(f"REVOKE UPDATE (status) ON TABLE public.user_membership FROM {ADMIN}")
    op.execute(f"DROP POLICY IF EXISTS {POLICY} ON public.{INVITATION}")
    op.execute(f"ALTER TABLE public.{INVITATION} DISABLE ROW LEVEL SECURITY")
    op.execute(f"REVOKE ALL ON TABLE public.{INVITATION} FROM {ADMIN}")
