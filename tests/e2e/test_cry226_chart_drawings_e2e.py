"""Compose PostgreSQL E2E cho CRY-226: bảng chart_drawing với RLS theo workspace + thành viên."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

from scripts.docker_image import build_image_reference, ensure_image_available

NEW_HEAD = "c8e9a0b1d2f3"
PREVIOUS_HEAD = "7a2b4c6d8e0f"


VERIFY_SCRIPT = """
import asyncio
import os
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from trading_bot.adapters.database.models.entities import UserAccount, UserMembership, Workspace
from trading_bot.application.chart_drawings import ChartDrawingService
from trading_bot.auth.policy import Principal, Role


async def main() -> None:
    pw = Path("/run/secrets/postgres_password").read_text(encoding="utf-8").strip()
    admin_url = URL.create(
        "postgresql+psycopg",
        username="crypidian_admin",
        password=pw,
        host=os.environ.get("TRADING_BOT_DATABASE_HOST", "postgres"),
        database=os.environ.get("TRADING_BOT_DATABASE_NAME", "crypidian"),
    )
    admin_engine = create_async_engine(admin_url)

    web_pw = Path("/run/secrets/database_admin_web_password").read_text(encoding="utf-8").strip()
    web_url = URL.create(
        "postgresql+psycopg",
        username="crypidian_admin_web",
        password=web_pw,
        host=os.environ.get("TRADING_BOT_DATABASE_HOST", "postgres"),
        database=os.environ.get("TRADING_BOT_DATABASE_NAME", "crypidian"),
    )
    web_engine = create_async_engine(web_url)
    web_sessions = async_sessionmaker(web_engine, expire_on_commit=False)

    ws1, ws2 = uuid4(), uuid4()
    u1, u2, u3 = uuid4(), uuid4(), uuid4()
    m1, m2, m3 = uuid4(), uuid4(), uuid4()

    try:
        admin_sessions = async_sessionmaker(admin_engine, expire_on_commit=False)
        async with admin_sessions() as s, s.begin():
            s.add_all([
                Workspace(
                    id=ws1, name="WS1", slug=f"ws1-{ws1.hex[:6]}", mode="PAPER", status="ACTIVE"
                ),
                Workspace(
                    id=ws2, name="WS2", slug=f"ws2-{ws2.hex[:6]}", mode="PAPER", status="ACTIVE"
                ),
                UserAccount(
                    id=u1,
                    email_normalized=f"u1-{u1.hex[:6]}@e2e.test",
                    password_hash="x",
                    status="ACTIVE",
                ),
                UserAccount(
                    id=u2,
                    email_normalized=f"u2-{u2.hex[:6]}@e2e.test",
                    password_hash="x",
                    status="ACTIVE",
                ),
                UserAccount(
                    id=u3,
                    email_normalized=f"u3-{u3.hex[:6]}@e2e.test",
                    password_hash="x",
                    status="ACTIVE",
                ),
            ])
            await s.flush()
            s.add_all([
                UserMembership(id=m1, workspace_id=ws1, user_id=u1, status="ACTIVE"),
                UserMembership(id=m2, workspace_id=ws1, user_id=u2, status="ACTIVE"),
                UserMembership(id=m3, workspace_id=ws2, user_id=u3, status="ACTIVE"),
            ])

        p1 = Principal(
            user_id=u1,
            membership_id=m1,
            workspace_id=ws1,
            roles=frozenset({Role.OWNER}),
            mfa_verified_at=None,
        )
        p2 = Principal(
            user_id=u2,
            membership_id=m2,
            workspace_id=ws1,
            roles=frozenset({Role.ANALYST_REVIEWER}),
            mfa_verified_at=None,
        )
        p3 = Principal(
            user_id=u3,
            membership_id=m3,
            workspace_id=ws2,
            roles=frozenset({Role.OWNER}),
            mfa_verified_at=None,
        )

        service = ChartDrawingService(web_sessions)
        await service.save_drawings(
            p1,
            symbol="BTCUSDT",
            drawings=[
                {"id": "d1", "type": "hline", "points": [{"time": 1700000000, "price": 65000}]}
            ],
        )

        # Member 1 đọc lại được bản vẽ của chính mình.
        got1 = await service.get_drawings(p1, symbol="BTCUSDT")
        assert len(got1["drawings"]) == 1 and got1["drawings"][0]["id"] == "d1", got1

        # Member 2 cùng workspace nhưng khác membership_id -> RLS cô lập, thấy rỗng.
        got2 = await service.get_drawings(p2, symbol="BTCUSDT")
        assert got2["drawings"] == [], got2

        # Member 3 khác workspace -> RLS cô lập, thấy rỗng.
        got3 = await service.get_drawings(p3, symbol="BTCUSDT")
        assert got3["drawings"] == [], got3

        # Kiểm tra DB check constraint > 200 hình bị từ chối ở tầng PostgreSQL.
        too_many = [
            {"id": f"x{i}", "type": "hline", "points": [{"time": 1700000000, "price": 100}]}
            for i in range(201)
        ]
        try:
            async with web_sessions() as s, s.begin():
                await s.execute(
                    text("SELECT set_config('app.workspace_id', :w, true)"),
                    {"w": str(ws1)},
                )
                await s.execute(
                    text("SELECT set_config('app.actor_membership_id', :m, true)"),
                    {"m": str(m1)},
                )
                import json
                await s.execute(
                    text(
                        "INSERT INTO chart_drawing("
                        "id, workspace_id, membership_id, symbol, drawings"
                        ") VALUES (:id, :w, :m, 'ETHUSDT', CAST(:d AS jsonb))"
                    ),
                    {"id": uuid4(), "w": ws1, "m": m1, "d": json.dumps(too_many)},
                )
            raise AssertionError("DB phải từ chối > 200 hình vẽ")
        except IntegrityError:
            pass

        print("CRY226_E2E_OK")
    finally:
        await web_engine.dispose()
        await admin_engine.dispose()


asyncio.run(main())
"""


def test_cry226_chart_drawing_rls_and_migration_roundtrip() -> None:
    repo_root = Path(__file__).parents[2]
    subprocess.run(
        [sys.executable, "scripts/prepare_local_secrets.py"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    image = build_image_reference(repo_root)
    ensure_image_available(repo_root, image)
    project = f"crypidian-cry226-{uuid.uuid4().hex[:8]}"
    env = os.environ | {"CRYPIDIAN_APP_IMAGE": image}
    base = [
        "docker",
        "compose",
        "--profile",
        "paper",
        "--project-name",
        project,
        "-f",
        "compose.yaml",
    ]

    def compose(*args: str) -> subprocess.CompletedProcess[str]:
        res = subprocess.run(
            [*base, *args],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
        )
        assert res.returncode == 0, f"{args!r}\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        return res

    try:
        compose("up", "-d", "--wait", "--wait-timeout", "180", "postgres")
        compose("run", "--rm", "--no-deps", "db-provisioner")
        compose("run", "--rm", "--no-deps", "migrator", "alembic", "upgrade", "head")
        compose("run", "--rm", "--no-deps", "migrator", "alembic", "check")
        heads = compose("run", "--rm", "--no-deps", "migrator", "alembic", "heads")
        assert heads.stdout.count("(head)") == 1, heads.stdout
        assert f"{NEW_HEAD} (head)" in heads.stdout, heads.stdout

        out = compose("run", "--rm", "--no-deps", "db-provisioner", "python", "-c", VERIFY_SCRIPT)
        assert "CRY226_E2E_OK" in out.stdout, out.stdout

        compose("run", "--rm", "--no-deps", "migrator", "alembic", "downgrade", PREVIOUS_HEAD)
        compose("run", "--rm", "--no-deps", "migrator", "alembic", "upgrade", "head")
    finally:
        subprocess.run(
            [*base, "down", "-v", "--remove-orphans"],
            cwd=repo_root,
            env=env,
            check=False,
        )
