"""CRY-483 E2E: Owner-only notification API, DB least-privilege & RLS isolation trên PostgreSQL Compose."""
# ruff: noqa: E501

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

from scripts.docker_image import build_image_reference, ensure_image_available


def test_owner_notification_read_scope_and_api_e2e() -> None:
    repo_root = Path(__file__).parents[2]
    subprocess.run(
        [sys.executable, "scripts/prepare_local_secrets.py"],
        check=True,
        cwd=repo_root,
        capture_output=True,
    )
    project = f"crypidian-cry483-e2e-{uuid.uuid4().hex[:10]}"
    image = build_image_reference(repo_root)
    env = os.environ | {"CRYPIDIAN_APP_IMAGE": image}
    base_cmd = [
        "docker",
        "compose",
        "--profile",
        "paper",
        "--project-name",
        project,
        "-f",
        "compose.yaml",
    ]
    vol_args = [
        "-v",
        f"{repo_root / 'migrations'}:/app/migrations:ro",
        "-v",
        f"{repo_root / 'src/trading_bot'}:/app/src/trading_bot:ro",
        "-v",
        f"{repo_root / '.secrets'}:/run/secrets:ro",
    ]

    drill_code = r"""
import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from trading_bot.admin.owner_notifications_router import _OWNER_READ_POLICY, router as owner_notifications_router
from trading_bot.auth.policy import Permission, Principal, Role
from trading_bot.auth.router import current_identity
from trading_bot.auth.service import AuthIdentity


async def run_drill() -> None:
    pw = open("/run/secrets/postgres_password", encoding="utf-8").read().strip()
    seed_url = f"postgresql+psycopg://crypidian_admin:{pw}@postgres:5432/crypidian"
    web_pw = open("/run/secrets/database_admin_web_password", encoding="utf-8").read().strip()
    web_url = f"postgresql+psycopg://crypidian_admin_web:{web_pw}@postgres:5432/crypidian"
    worker_pw = open("/run/secrets/database_signal_worker_password", encoding="utf-8").read().strip()
    worker_url = f"postgresql+psycopg://crypidian_signal_worker:{worker_pw}@postgres:5432/crypidian"

    seed_eng = create_async_engine(seed_url)
    web_eng = create_async_engine(web_url)
    worker_eng = create_async_engine(worker_url)
    web_sessions = async_sessionmaker(web_eng, expire_on_commit=False)

    t0 = datetime(2026, 12, 2, 2, 0, tzinfo=UTC)
    ws_a, ws_b = uuid4(), uuid4()
    u_a1, u_a2, u_op, u_an, u_b1 = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    m_a1, m_a2, m_op, m_an, m_b1 = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    b_a1, b_a2, b_b1 = uuid4(), uuid4(), uuid4()

    events_a: list[UUID] = []
    evt_b1 = uuid4()

    async with seed_eng.begin() as conn:
        for ws, slug in ((ws_a, "ws-483-a"), (ws_b, "ws-483-b")):
            await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws)})
            await conn.execute(
                text("INSERT INTO workspace (id, slug, name, mode, status) VALUES (:id, :slug, :slug, 'PAPER', 'ACTIVE')"),
                {"id": ws, "slug": slug},
            )
        for uid, em in (
            (u_a1, "a1@483.test"),
            (u_a2, "a2@483.test"),
            (u_op, "op@483.test"),
            (u_an, "an@483.test"),
            (u_b1, "b1@483.test"),
        ):
            await conn.execute(
                text("INSERT INTO user_account (id, email_normalized, password_hash, status) VALUES (:id, :em, 'h', 'ACTIVE')"),
                {"id": uid, "em": em},
            )

        await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        for mid, uid, role in (
            (m_a1, u_a1, "owner"),
            (m_a2, u_a2, "owner"),
            (m_op, u_op, "operator"),
            (m_an, u_an, "analyst"),
        ):
            await conn.execute(
                text("INSERT INTO user_membership (id, workspace_id, user_id, status) VALUES (:id, :ws, :uid, 'ACTIVE')"),
                {"id": mid, "ws": ws_a, "uid": uid},
            )
            await conn.execute(
                text("INSERT INTO role_binding (id, workspace_id, membership_id, role) VALUES (:id, :ws, :mid, :role)"),
                {"id": uuid4(), "ws": ws_a, "mid": mid, "role": role},
            )
        for bid, mid, tg in ((b_a1, m_a1, "83001"), (b_a2, m_a2, "83002")):
            await conn.execute(
                text("INSERT INTO telegram_binding (id, workspace_id, membership_id, telegram_user_id, verified_at) VALUES (:id, :ws, :mid, :tg, :now)"),
                {"id": bid, "ws": ws_a, "mid": mid, "tg": tg, "now": t0},
            )

        # Seed 25 events ở Workspace A để kiểm tra pagination 20 + cursor
        for i in range(25):
            eid = uuid4()
            events_a.append(eid)
            ts = t0 + timedelta(seconds=i)
            await conn.execute(
                text(
                    "INSERT INTO outbox_event (id, workspace_id, event_type, aggregate_type, aggregate_id, occurred_at, created_at, "
                    "correlation_id, idempotency_key, schema_version, payload, status, attempts) "
                    "VALUES (:id, :ws, 'bot.paused', 'bot_instance', :agg, :ts, :ts, :corr, :ik, 1, CAST(:pl AS jsonb), 'DELIVERED', 1)"
                ),
                {
                    "id": eid,
                    "ws": ws_a,
                    "agg": uuid4(),
                    "ts": ts,
                    "corr": uuid4(),
                    "ik": f"ik-483-{i}",
                    "pl": json.dumps({"reason": f"Pause #{i}", "chat_id": "83001"}),
                },
            )

        # Workspace B
        await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_b)})
        await conn.execute(
            text("INSERT INTO user_membership (id, workspace_id, user_id, status) VALUES (:id, :ws, :uid, 'ACTIVE')"),
            {"id": m_b1, "ws": ws_b, "uid": u_b1},
        )
        await conn.execute(
            text("INSERT INTO role_binding (id, workspace_id, membership_id, role) VALUES (:id, :ws, :mid, 'owner')"),
            {"id": uuid4(), "ws": ws_b, "mid": m_b1},
        )
        await conn.execute(
            text("INSERT INTO telegram_binding (id, workspace_id, membership_id, telegram_user_id, verified_at) VALUES (:id, :ws, :mid, '83009', :now)"),
            {"id": b_b1, "ws": ws_b, "mid": m_b1, "now": t0},
        )
        await conn.execute(
            text(
                "INSERT INTO outbox_event (id, workspace_id, event_type, aggregate_type, aggregate_id, occurred_at, created_at, "
                "correlation_id, idempotency_key, schema_version, payload, status, attempts) "
                "VALUES (:id, :ws, 'bot.killed', 'workspace', :ws, :ts, :ts, :corr, 'ik-483-b1', 1, CAST(:pl AS jsonb), 'PENDING', 0)"
            ),
            {"id": evt_b1, "ws": ws_b, "ts": t0, "corr": uuid4(), "pl": json.dumps({"reason": "WS B event"})},
        )

    # Signal worker tạo manifest & delivery cho event mới nhất ở Workspace A (A1 SENT, A2 DEAD)
    latest_a = events_a[-1]
    manifest_id = uuid4()
    async with worker_eng.begin() as conn:
        await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        await conn.execute(
            text("INSERT INTO owner_notification_recipient_manifest (id, workspace_id, outbox_event_id, resolved_at, recipient_count) VALUES (:id, :ws, :eid, :now, 2)"),
            {"id": manifest_id, "ws": ws_a, "eid": latest_a, "now": t0},
        )
        await conn.execute(
            text(
                "INSERT INTO owner_notification_delivery (id, workspace_id, manifest_id, outbox_event_id, telegram_binding_id, membership_id, state, attempts, completed_at) "
                "VALUES (:id, :ws, :mid, :eid, :bid, :mem, 'SENT', 1, :now)"
            ),
            {"id": uuid4(), "ws": ws_a, "mid": manifest_id, "eid": latest_a, "bid": b_a1, "mem": m_a1, "now": t0},
        )
        await conn.execute(
            text(
                "INSERT INTO owner_notification_delivery (id, workspace_id, manifest_id, outbox_event_id, telegram_binding_id, membership_id, state, attempts, completed_at, last_error_code) "
                "VALUES (:id, :ws, :mid, :eid, :bid, :mem, 'DEAD', 5, :now, 'TELEGRAM_DEFINITIVE_REJECTION')"
            ),
            {"id": uuid4(), "ws": ws_a, "mid": manifest_id, "eid": latest_a, "bid": b_a2, "mem": m_a2, "now": t0},
        )

    # 1. Kiểm tra DB least-privilege & RLS trực tiếp với crypidian_admin_web
    async with web_eng.connect() as conn:
        await conn.execute(
            text("SELECT set_config('app.workspace_id', :ws, true), set_config('app.membership_id', :mem, true)"),
            {"ws": str(ws_a), "mem": str(m_a1)},
        )
        # Bị chặn đọc manifest & cột ngoài allowlist trên outbox_event
        for sql in (
            "SELECT count(*) FROM owner_notification_recipient_manifest",
            "SELECT correlation_id FROM outbox_event LIMIT 1",
        ):
            failed = False
            try:
                await conn.execute(text(sql))
            except ProgrammingError:
                failed = True
                await conn.rollback()
            assert failed, f"Expected permission denied for: {sql}"

        # Direct SELECT trên owner_notification_delivery bị từ chối; đọc qua projection cho đúng Owner A1
        failed_deliv = False
        try:
            await conn.execute(text("SELECT state FROM owner_notification_delivery LIMIT 1"))
        except ProgrammingError:
            failed_deliv = True
            await conn.rollback()
        assert failed_deliv, "Expected permission denied for direct owner_notification_delivery SELECT"

        await conn.execute(
            text("SELECT set_config('app.workspace_id', :ws, true), set_config('app.membership_id', :mem, true)"),
            {"ws": str(ws_a), "mem": str(m_a1)},
        )
        states = (
            await conn.scalars(
                text("SELECT delivery_status FROM public.wp04f_project_owner_deliveries(:ws, :mem, NULL)"),
                {"ws": ws_a, "mem": m_a1},
            )
        ).all()
        assert states == ["SENT"], states

        # Non-Owner (Operator) hoặc sai scope trả 0 dòng từ projection
        await conn.execute(
            text("SELECT set_config('app.workspace_id', :ws, true), set_config('app.membership_id', :mem, true)"),
            {"ws": str(ws_a), "mem": str(m_op)},
        )
        op_rows = (
            await conn.scalars(
                text("SELECT delivery_status FROM public.wp04f_project_owner_deliveries(:ws, :mem, NULL)"),
                {"ws": ws_a, "mem": m_op},
            )
        ).all()
        assert op_rows == []

    # 2. Kiểm tra qua FastAPI router + crypidian_admin_web thật
    active_identity = [None]
    app = FastAPI()
    app.include_router(owner_notifications_router)
    app.state.session_factory = web_sessions
    app.dependency_overrides[current_identity] = lambda: active_identity[0]
    if _OWNER_READ_POLICY.dependency is not None:
        app.dependency_overrides[_OWNER_READ_POLICY.dependency] = lambda: active_identity[0]

    def _ident(uid: UUID, mid: UUID, ws: UUID, role: Role) -> AuthIdentity:
        return AuthIdentity(
            principal=Principal(
                user_id=uid,
                membership_id=mid,
                workspace_id=ws,
                roles=frozenset({role}),
                mfa_verified_at=t0,
            ),
            email="u@483.test",
        )

    with TestClient(app) as client:
        # Owner A1: page 1 (20 items) + cursor -> page 2 (5 items)
        active_identity[0] = _ident(u_a1, m_a1, ws_a, Role.OWNER)
        r1 = client.get("/api/v1/owner-notifications")
        assert r1.status_code == 200 and r1.headers["cache-control"] == "no-store"
        body1 = r1.json()
        assert len(body1["items"]) == 20 and body1["next_cursor"] is not None
        assert body1["items"][0]["event_id"] == str(latest_a)
        assert body1["items"][0]["delivery_status"] == "SENT"  # A1 thấy SENT, không thấy DEAD của A2
        assert "83001" not in json.dumps(body1) and "chat_id" not in json.dumps(body1)

        r2 = client.get(f"/api/v1/owner-notifications?cursor={body1['next_cursor']}")
        assert r2.status_code == 200 and len(r2.json()["items"]) == 5 and r2.json()["next_cursor"] is None

        # Owner A2 đọc cùng event -> thấy delivery_status=DEAD của riêng A2
        active_identity[0] = _ident(u_a2, m_a2, ws_a, Role.OWNER)
        ra2 = client.get(f"/api/v1/owner-notifications/{latest_a}")
        assert ra2.status_code == 200 and ra2.json()["item"]["delivery_status"] == "DEAD"

        # Owner A1 đoán event B -> 404; Owner B1 đoán event A -> 404
        active_identity[0] = _ident(u_a1, m_a1, ws_a, Role.OWNER)
        assert client.get(f"/api/v1/owner-notifications/{evt_b1}").status_code == 404
        active_identity[0] = _ident(u_b1, m_b1, ws_b, Role.OWNER)
        assert client.get(f"/api/v1/owner-notifications/{latest_a}").status_code == 404

        # Non-Owner (Operator / Risk Admin) -> 403
        for uid, mid, role in ((u_op, m_op, Role.OPERATOR), (u_an, m_an, Role.RISK_ADMIN)):
            active_identity[0] = _ident(uid, mid, ws_a, role)
            assert client.get("/api/v1/owner-notifications").status_code == 403
            assert client.get(f"/api/v1/owner-notifications/{latest_a}").status_code == 403

    await seed_eng.dispose()
    await web_eng.dispose()
    await worker_eng.dispose()
    print(json.dumps({"ok": True}))


asyncio.run(run_drill())
"""

    ensure_image_available(repo_root, image)
    try:
        subprocess.run(
            [*base_cmd, "up", "--detach", "--wait", "--wait-timeout", "180", "postgres"],
            env=env,
            cwd=repo_root,
            check=True,
        )
        subprocess.run(
            [*base_cmd, "run", "--rm", "--no-deps", "db-provisioner"],
            env=env,
            cwd=repo_root,
            check=True,
        )
        subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "-T",
                *vol_args,
                "migrator",
                "alembic",
                "upgrade",
                "head",
            ],
            env=env,
            cwd=repo_root,
            check=True,
        )
        subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "-T",
                *vol_args,
                "migrator",
                "alembic",
                "check",
            ],
            env=env,
            cwd=repo_root,
            check=True,
        )
        res = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "-T",
                *vol_args,
                "migrator",
                "python",
                "-c",
                drill_code,
            ],
            env=env,
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert res.returncode == 0, res.stdout + "\n" + res.stderr
        assert json.loads(res.stdout.strip().splitlines()[-1])["ok"] is True

        # Kiểm tra downgrade m6a7b8c9d0e1 -> re-upgrade n7b8c9d0e1f2
        subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "-T",
                *vol_args,
                "migrator",
                "alembic",
                "downgrade",
                "m6a7b8c9d0e1",
            ],
            env=env,
            cwd=repo_root,
            check=True,
        )
        subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "-T",
                *vol_args,
                "migrator",
                "alembic",
                "upgrade",
                "head",
            ],
            env=env,
            cwd=repo_root,
            check=True,
        )
    finally:
        subprocess.run(
            [*base_cmd, "down", "--volumes", "--remove-orphans"],
            env=env,
            cwd=repo_root,
            check=False,
            capture_output=True,
        )
