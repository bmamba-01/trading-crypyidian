# ruff: noqa: E501
"""PostgreSQL Compose E2E cho CRY-490 (WP-04F/Review3): Đa workspace allowlist cho signal-worker.

Chứng minh trên PostgreSQL thật với fake Telegram sender:
1. Hai workspace A và B đều được khai báo trong `TRADING_BOT_SIGNAL_NOTIFICATION_WORKSPACE_IDS`.
2. Mỗi workspace có Owner (A1 / B1) và non-Owner (Operator A2 / Operator B2) đã liên kết Telegram.
3. Tạo sự kiện đồng thời ở cả workspace A và workspace B; chạy đồng thời consumer cho từng
   workspace trong allowlist bằng role `crypidian_signal_worker`.
4. Cả hai workspace đều nhận đúng thông báo của riêng mình, tuyệt đối không cross-delivery và
   không gửi tới Operator.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from scripts.docker_image import build_image_reference, ensure_image_available


def test_multi_workspace_notification_allowlist_e2e() -> None:
    """Compose PostgreSQL E2E chứng minh 2 workspace đồng thời nhận đúng notification riêng."""
    repo_root = Path(__file__).resolve().parents[2]
    compose_file = repo_root / "compose.yaml"
    project_name = f"crypidian-cry490-e2e-{uuid4().hex[:10]}"
    env = os.environ.copy()
    env.setdefault("APP_IMAGE", build_image_reference(repo_root))
    env["CRYPIDIAN_APP_IMAGE"] = env["APP_IMAGE"]
    env["COMPOSE_PROJECT_NAME"] = project_name

    ensure_image_available(repo_root, env["APP_IMAGE"])
    subprocess.run(
        [sys.executable, str(repo_root / "scripts/prepare_local_secrets.py")],
        cwd=repo_root,
        check=True,
    )
    base_cmd = [
        "docker",
        "compose",
        "--profile",
        "paper",
        "--project-name",
        project_name,
        "-f",
        str(compose_file),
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
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from trading_bot.application.operational_alert_outbox import OperationalAlertOutboxConsumer
from trading_bot.config.settings import AppSettings


class _FakeSender:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []

    async def send_message(
        self,
        chat_id: int,
        text_body: str,
        *,
        message_thread_id: int | None = None,
    ) -> dict[str, object]:
        del message_thread_id
        self.sent.append((chat_id, text_body))
        return {"ok": True}


async def run_drill() -> None:
    admin_pw = open("/run/secrets/postgres_password", encoding="utf-8").read().strip()
    worker_pw = open("/run/secrets/database_signal_worker_password", encoding="utf-8").read().strip()
    seed_eng = create_async_engine(f"postgresql+psycopg://crypidian_admin:{admin_pw}@postgres:5432/crypidian")
    worker_eng = create_async_engine(f"postgresql+psycopg://crypidian_signal_worker:{worker_pw}@postgres:5432/crypidian")
    worker_sessions = async_sessionmaker(worker_eng, expire_on_commit=False)

    ws_a, ws_b = uuid4(), uuid4()
    u_a1, u_a2, u_b1, u_b2 = uuid4(), uuid4(), uuid4(), uuid4()
    m_a1, m_a2, m_b1, m_b2 = uuid4(), uuid4(), uuid4(), uuid4()
    b_a1, b_a2, b_b1, b_b2 = uuid4(), uuid4(), uuid4(), uuid4()
    evt_a, evt_b = uuid4(), uuid4()
    t0 = datetime(2026, 12, 2, 6, 30, tzinfo=UTC)

    async with seed_eng.begin() as conn:
        for ws, slug in ((ws_a, "ws-490-a"), (ws_b, "ws-490-b")):
            await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws)})
            await conn.execute(
                text("INSERT INTO workspace (id, slug, name, mode, status) VALUES (:id, :slug, :slug, 'PAPER', 'ACTIVE')"),
                {"id": ws, "slug": slug},
            )
        for uid, em in ((u_a1, "a1@490.test"), (u_a2, "a2@490.test"), (u_b1, "b1@490.test"), (u_b2, "b2@490.test")):
            await conn.execute(
                text("INSERT INTO user_account (id, email_normalized, password_hash, status) VALUES (:id, :em, 'h', 'ACTIVE')"),
                {"id": uid, "em": em},
            )
        for mid, ws, uid, role, bid, chat in (
            (m_a1, ws_a, u_a1, "owner", b_a1, 91001),
            (m_a2, ws_a, u_a2, "operator", b_a2, 91002),
            (m_b1, ws_b, u_b1, "owner", b_b1, 92001),
            (m_b2, ws_b, u_b2, "operator", b_b2, 92002),
        ):
            await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws)})
            await conn.execute(
                text("INSERT INTO user_membership (id, workspace_id, user_id, status) VALUES (:id, :ws, :uid, 'ACTIVE')"),
                {"id": mid, "ws": ws, "uid": uid},
            )
            await conn.execute(
                text("INSERT INTO role_binding (id, workspace_id, membership_id, role) VALUES (:id, :ws, :mid, :role)"),
                {"id": uuid4(), "ws": ws, "mid": mid, "role": role},
            )
            await conn.execute(
                text(
                    "INSERT INTO telegram_binding (id, workspace_id, membership_id, telegram_user_id, verified_at) "
                    "VALUES (:id, :ws, :mid, :tuid, :now)"
                ),
                {"id": bid, "ws": ws, "mid": mid, "tuid": str(chat), "now": t0},
            )
        for eid, ws, reason, ik in (
            (evt_a, ws_a, "Sự kiện workspace A", "490-a"),
            (evt_b, ws_b, "Sự kiện workspace B", "490-b"),
        ):
            await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws)})
            await conn.execute(
                text(
                    "INSERT INTO outbox_event (id, workspace_id, event_type, aggregate_type, aggregate_id, occurred_at, correlation_id, idempotency_key, schema_version, payload, available_at, status, attempts) "
                    "VALUES (:id, :ws, 'bot.paused', 'bot_control', :aid, :occ, :cid, :ik, 1, CAST(:pl AS jsonb), :occ, 'PENDING', 0)"
                ),
                {"id": eid, "ws": ws, "aid": uuid4(), "occ": t0, "cid": uuid4(), "ik": ik, "pl": json.dumps({"reason": reason})},
            )

    settings = AppSettings(
        process_role="signal-worker",
        app_env="local",
        trading_mode="PAPER",
        database_user="crypidian_signal_worker",
        database_password_file=Path("/run/secrets/database_signal_worker_password"),
        signal_workspace_id=ws_a,
        signal_notification_workspace_ids=f"{ws_a},{ws_b}",
        signal_worker_local_recording_sender=True,
    )
    allowlist = settings.effective_signal_notification_workspace_ids()
    assert allowlist == (ws_a, ws_b)

    sender = _FakeSender()
    consumers = [
        OperationalAlertOutboxConsumer(
            worker_sessions,
            sender=sender,
            workspace_id=ws_id,
            now_provider=lambda: t0,
        )
        for ws_id in allowlist
    ]
    await asyncio.gather(*(c.tick() for c in consumers))

    by_chat = {cid: body for cid, body in sender.sent}
    assert set(by_chat) == {91001, 92001}, by_chat
    assert str(evt_a) in by_chat[91001]
    assert str(evt_b) not in by_chat[91001]
    assert str(evt_b) in by_chat[92001]
    assert str(evt_a) not in by_chat[92001]

    await seed_eng.dispose()
    await worker_eng.dispose()
    print(json.dumps({"ok": True}))


asyncio.run(run_drill())
"""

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
        )
        assert res.returncode == 0, res.stdout + "\n" + res.stderr
        assert '"ok": true' in res.stdout, res.stdout
    finally:
        subprocess.run(
            [*base_cmd, "down", "-v", "--remove-orphans"],
            env=env,
            cwd=repo_root,
            check=False,
        )
