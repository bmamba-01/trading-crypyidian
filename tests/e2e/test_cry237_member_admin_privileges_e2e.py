"""Compose PostgreSQL E2E cho CRY-237: quyền DB tối thiểu của quản trị thành viên/lời mời.

Chứng minh trên PostgreSQL thật, bằng role ``crypidian_admin_web`` (NOSUPERUSER, không BYPASSRLS):
- sau ``upgrade head``: thu hồi thành viên (UPDATE status), đổi vai trò (DELETE role_binding),
  đổi trạng thái lời mời (UPDATE status/accepted_at) chạy được; RLS cách ly lời mời giữa hai
  workspace; DELETE membership/invitation và sửa ``token_hash`` vẫn bị từ chối;
- sau ``downgrade 4c9e2a1b7d08``: các quyền trên bị thu hồi đúng như trước migration;
- ``upgrade head`` lại hoạt động (idempotent theo vòng upgrade/downgrade).
"""

# ruff: noqa: E501  (script SQL/ORM nhúng chạy trong container, giữ nguyên từng dòng cho dễ đọc)

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from scripts.docker_image import build_image_reference, ensure_image_available

PREVIOUS_HEAD = "4c9e2a1b7d08"
NEW_HEAD = "7a2b4c6d8e0f"

VERIFY_SCRIPT = r"""
import asyncio, hashlib, os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from trading_bot.adapters.database.engine import (
    create_database_engine, create_session_factory, database_url_from_secret,
)
from trading_bot.adapters.database.models import (
    RoleBinding, UserAccount, UserInvitation, UserMembership, Workspace,
)

WS_A = UUID(os.environ["E2E_WS_A"])
WS_B = UUID(os.environ["E2E_WS_B"])


async def bind(session, ws):
    await session.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws)})


async def expect_denied(sessions, ws, sql, params, label):
    try:
        async with sessions() as session, session.begin():
            await bind(session, ws)
            await session.execute(text(sql), params)
    except DBAPIError as error:
        assert "permission denied" in str(error.orig).lower(), f"{label}: {error.orig}"
        return
    raise AssertionError(f"{label}: lẽ ra phải bị từ chối quyền")


async def seed(sessions):
    ids = {}
    for tag, ws in (("A", WS_A), ("B", WS_B)):
        async with sessions() as session, session.begin():
            await bind(session, ws)
            session.add(Workspace(id=ws, name=f"WS {tag}", slug=f"cry237-{tag.lower()}-{ws.hex[:8]}",
                                  mode="PAPER", status="ACTIVE"))
            await session.flush()
            owner_user = UserAccount(id=uuid4(), email_normalized=f"o-{tag}-{ws.hex[:6]}@e2e.test",
                                     password_hash="x", status="ACTIVE")
            op_user = UserAccount(id=uuid4(), email_normalized=f"p-{tag}-{ws.hex[:6]}@e2e.test",
                                  password_hash="x", status="ACTIVE")
            session.add_all([owner_user, op_user])
            await session.flush()
            owner = UserMembership(id=uuid4(), workspace_id=ws, user_id=owner_user.id, status="ACTIVE")
            op = UserMembership(id=uuid4(), workspace_id=ws, user_id=op_user.id, status="ACTIVE")
            session.add_all([owner, op])
            await session.flush()
            session.add_all([
                RoleBinding(id=uuid4(), workspace_id=ws, membership_id=owner.id, role="owner"),
                RoleBinding(id=uuid4(), workspace_id=ws, membership_id=op.id, role="operator"),
            ])
            inv = UserInvitation(
                id=uuid4(), workspace_id=ws, email=f"n-{tag}@e2e.test", role="analyst_reviewer",
                token_hash=hashlib.sha256(uuid4().bytes).hexdigest(), invited_by=owner.id,
                status="PENDING", expires_at=datetime.now(UTC) + timedelta(hours=24),
            )
            session.add(inv)
            ids[tag] = {"owner": owner.id, "op": op.id, "inv": inv.id}
    return ids


async def after_upgrade(sessions):
    ids = await seed(sessions)
    a = ids["A"]
    async with sessions() as session, session.begin():
        await bind(session, WS_A)
        res = await session.execute(
            text("UPDATE user_membership SET status = 'REVOKED' WHERE id = :id"), {"id": a["op"]}
        )
        assert res.rowcount == 1, "thu hồi thành viên phải cập nhật đúng 1 dòng"
        res = await session.execute(
            text("DELETE FROM role_binding WHERE membership_id = :id"), {"id": a["op"]}
        )
        assert res.rowcount == 1, "đổi vai trò phải xóa được role_binding cũ"
        res = await session.execute(
            text("UPDATE user_invitation SET status = 'ACCEPTED', accepted_at = now() WHERE id = :id"),
            {"id": a["inv"]},
        )
        assert res.rowcount == 1, "chấp nhận lời mời phải cập nhật status/accepted_at"
        row = (await session.execute(
            text("SELECT status, accepted_at FROM user_invitation WHERE id = :id"), {"id": a["inv"]}
        )).one()
        assert row.status == "ACCEPTED" and row.accepted_at is not None
    # RLS: workspace B không thấy và không sửa được lời mời của A.
    async with sessions() as session, session.begin():
        await bind(session, WS_B)
        seen = (await session.execute(
            text("SELECT count(*) FROM user_invitation WHERE id = :id"), {"id": a["inv"]}
        )).scalar_one()
        assert seen == 0, "RLS phải ẩn lời mời của workspace khác"
        res = await session.execute(
            text("UPDATE user_invitation SET status = 'REVOKED' WHERE id = :id"), {"id": a["inv"]}
        )
        assert res.rowcount == 0, "RLS phải chặn sửa lời mời của workspace khác"
    # Quyền vẫn tối thiểu.
    await expect_denied(sessions, WS_A, "DELETE FROM user_membership WHERE id = :id",
                        {"id": a["op"]}, "DELETE user_membership")
    await expect_denied(sessions, WS_A, "DELETE FROM user_invitation WHERE id = :id",
                        {"id": a["inv"]}, "DELETE user_invitation")
    await expect_denied(sessions, WS_A, "UPDATE user_invitation SET token_hash = 'x' WHERE id = :id",
                        {"id": a["inv"]}, "UPDATE token_hash")
    await expect_denied(sessions, WS_A, "UPDATE user_membership SET user_id = user_id WHERE id = :id",
                        {"id": a["op"]}, "UPDATE user_membership.user_id")


async def after_downgrade(sessions):
    ws = WS_A
    await expect_denied(sessions, ws, "UPDATE user_membership SET status = 'ACTIVE' WHERE true",
                        {}, "UPDATE status sau downgrade")
    await expect_denied(sessions, ws, "DELETE FROM role_binding WHERE true",
                        {}, "DELETE role_binding sau downgrade")
    await expect_denied(sessions, ws, "SELECT count(*) FROM user_invitation",
                        {}, "SELECT user_invitation sau downgrade")


async def main():
    mode = os.environ["VERIFY_MODE"]
    url = database_url_from_secret(
        username=os.environ["TRADING_BOT_DATABASE_USER"],
        password_file=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]),
        host="postgres", database="crypidian",
    )
    engine = create_database_engine(url)
    sessions = create_session_factory(engine)
    if mode == "after_upgrade":
        await after_upgrade(sessions)
    elif mode == "after_downgrade":
        await after_downgrade(sessions)
    elif mode == "after_reupgrade":
        await expect_denied(sessions, WS_A, "DELETE FROM user_membership WHERE true", {},
                            "DELETE user_membership sau upgrade lại")
    await engine.dispose()
    print(f"VERIFY_OK:{mode}")

asyncio.run(main())
"""


def test_cry237_member_admin_privileges_e2e() -> None:
    """E2E Postgres thật: quyền hẹp của admin-web cho thành viên/lời mời qua upgrade/downgrade."""
    repo_root = Path(__file__).resolve().parents[2]
    project_name = f"crypidian-cry237-{uuid4().hex[:10]}"
    image = build_image_reference(repo_root)
    env = os.environ.copy()
    env["APP_IMAGE"] = image
    env["CRYPIDIAN_APP_IMAGE"] = image
    env["COMPOSE_PROJECT_NAME"] = project_name
    env["E2E_WS_A"] = str(uuid4())
    env["E2E_WS_B"] = str(uuid4())

    ensure_image_available(repo_root, image)
    subprocess.run(
        [sys.executable, str(repo_root / "scripts/prepare_local_secrets.py")],
        cwd=repo_root,
        check=True,
    )
    base_cmd = [
        "docker", "compose", "--profile", "paper", "--profile", "learning",
        "--project-name", project_name, "-f", str(repo_root / "compose.yaml"),
    ]  # fmt: skip

    def compose(*args: str, capture: bool = False) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*base_cmd, *args],
            cwd=repo_root,
            env=env,
            check=not capture,
            capture_output=capture,
            text=True,
        )

    def verify(mode: str) -> None:
        out = compose(
            "run", "--rm", "--no-deps",
            "-e", "E2E_WS_A", "-e", "E2E_WS_B", "-e", f"VERIFY_MODE={mode}",
            "admin-web", "/app/.venv/bin/python", "-c", VERIFY_SCRIPT,
            capture=True,
        )  # fmt: skip
        assert out.returncode == 0, f"{out.stdout}\n{out.stderr}"
        assert f"VERIFY_OK:{mode}" in out.stdout, out.stdout

    try:
        compose("up", "-d", "--wait", "--wait-timeout", "180", "postgres")
        compose("run", "--rm", "--no-deps", "db-provisioner")
        compose("run", "--rm", "--no-deps", "migrator", "alembic", "upgrade", "head")
        compose("run", "--rm", "--no-deps", "migrator", "alembic", "check")
        heads = compose("run", "--rm", "--no-deps", "migrator", "alembic", "heads", capture=True)
        assert heads.stdout.count("(head)") == 1, heads.stdout
        assert f"{NEW_HEAD} (head)" in heads.stdout, heads.stdout

        verify("after_upgrade")

        compose("run", "--rm", "--no-deps", "migrator", "alembic", "downgrade", PREVIOUS_HEAD)
        verify("after_downgrade")

        compose("run", "--rm", "--no-deps", "migrator", "alembic", "upgrade", "head")
        verify("after_reupgrade")
    finally:
        subprocess.run(
            [*base_cmd, "down", "-v", "--remove-orphans"],
            cwd=repo_root,
            env=env,
            check=False,
        )
