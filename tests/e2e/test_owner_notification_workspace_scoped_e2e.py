# ruff: noqa: E501
"""PostgreSQL/Compose acceptance cho fan-out và lịch sử chỉ trong workspace sở hữu event."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from scripts.docker_image import build_image_reference, ensure_image_available


def test_owner_notification_delivery_and_history_never_cross_workspace() -> None:
    """Hai Owner A nhận event A; Owner B chỉ nhận/đọc event B bằng role DB thật."""
    repo_root = Path(__file__).resolve().parents[2]
    project = f"crypidian-wp04f-scope-{uuid4().hex[:10]}"
    image = build_image_reference(repo_root)
    ensure_image_available(repo_root, image)
    subprocess.run(
        [sys.executable, "scripts/prepare_local_secrets.py"],
        check=True,
        cwd=repo_root,
        capture_output=True,
    )
    env = os.environ | {"CRYPIDIAN_APP_IMAGE": image}
    compose = [
        "docker",
        "compose",
        "--profile",
        "paper",
        "--project-name",
        project,
        "-f",
        "compose.yaml",
    ]
    mounts = [
        "-v",
        f"{repo_root / 'migrations'}:/app/migrations:ro",
        "-v",
        f"{repo_root / 'src/trading_bot'}:/app/src/trading_bot:ro",
        "-v",
        f"{repo_root / '.secrets'}:/run/secrets:ro",
    ]
    drill = r"""
import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from trading_bot.adapters.database.models import (
    OutboxEvent,
    OwnerNotificationDelivery,
    OwnerNotificationRecipientManifest,
)
from trading_bot.application.operational_alert_outbox import OperationalAlertOutboxConsumer
from trading_bot.application.owner_notifications import get_owner_notification
from trading_bot.application.outbox import UnitOfWork
from trading_bot.config.settings import AppSettings


class FakeSender:
    def __init__(self):
        self.messages = []

    async def send_message(self, chat_id, text_body, *, message_thread_id=None, reply_to_message_id=None):
        self.messages.append((chat_id, text_body))
        return {"ok": True}


async def main():
    secret = Path("/run/secrets/postgres_password").read_text(encoding="utf-8").strip()
    worker_secret = Path("/run/secrets/database_signal_worker_password").read_text(encoding="utf-8").strip()
    web_secret = Path("/run/secrets/database_admin_web_password").read_text(encoding="utf-8").strip()
    seed_engine = create_async_engine(f"postgresql+psycopg://crypidian_admin:{secret}@postgres:5432/crypidian")
    worker_engine = create_async_engine(f"postgresql+psycopg://crypidian_signal_worker:{worker_secret}@postgres:5432/crypidian")
    web_engine = create_async_engine(f"postgresql+psycopg://crypidian_admin_web:{web_secret}@postgres:5432/crypidian")
    seed_sessions = async_sessionmaker(seed_engine, expire_on_commit=False)
    worker_sessions = async_sessionmaker(worker_engine, expire_on_commit=False)
    web_sessions = async_sessionmaker(web_engine, expire_on_commit=False)

    now = datetime(2026, 12, 2, 8, 0, tzinfo=UTC)
    ws_a, ws_b = uuid4(), uuid4()
    user_a1, user_a2, user_b = uuid4(), uuid4(), uuid4()
    member_a1, member_a2, member_b = uuid4(), uuid4(), uuid4()
    binding_a1, binding_a2, binding_b = uuid4(), uuid4(), uuid4()
    event_a_runtime, event_a_approval, event_a_history, event_b_strategy = (uuid4() for _ in range(4))

    async with seed_engine.begin() as conn:
        for workspace_id, label in ((ws_a, "a"), (ws_b, "b")):
            await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(workspace_id)})
            await conn.execute(
                text("INSERT INTO workspace (id, slug, name, mode, status) VALUES (:id, :slug, :slug, 'PAPER', 'ACTIVE')"),
                {"id": workspace_id, "slug": f"wp04f-{label}-{workspace_id.hex[:8]}"},
            )
        for user_id, label in ((user_a1, "a1"), (user_a2, "a2"), (user_b, "b1")):
            await conn.execute(
                text("INSERT INTO user_account (id, email_normalized, password_hash, status) VALUES (:id, :email, 'seed', 'ACTIVE')"),
                {"id": user_id, "email": f"{label}-{user_id.hex[:8]}@wp04f.test"},
            )
        for member_id, workspace_id, user_id, role in (
            (member_a1, ws_a, user_a1, "owner"),
            (member_a2, ws_a, user_a2, "OWNER"),
            (member_b, ws_b, user_b, "owner"),
        ):
            await conn.execute(
                text("INSERT INTO user_membership (id, workspace_id, user_id, status) VALUES (:id, :ws, :user, 'ACTIVE')"),
                {"id": member_id, "ws": workspace_id, "user": user_id},
            )
            await conn.execute(
                text("INSERT INTO role_binding (id, workspace_id, membership_id, role) VALUES (:id, :ws, :member, :role)"),
                {"id": uuid4(), "ws": workspace_id, "member": member_id, "role": role},
            )
        for binding_id, workspace_id, member_id, chat_id in (
            (binding_a1, ws_a, member_a1, "91001"),
            (binding_a2, ws_a, member_a2, "91002"),
            (binding_b, ws_b, member_b, "92001"),
        ):
            await conn.execute(
                text("INSERT INTO telegram_binding (id, workspace_id, membership_id, telegram_user_id, verified_at) VALUES (:id, :ws, :member, :chat, :now)"),
                {"id": binding_id, "ws": workspace_id, "member": member_id, "chat": chat_id, "now": now},
            )

        event_rows = (
            (event_a_runtime, ws_a, "bot.paused", "bot", {"reason": "A pause"}),
            (event_a_approval, ws_a, "approval.approved", "approval_request", {"reason": "A approved", "status": "APPROVED"}),
            (event_a_history, ws_a, "approval.cancelled", "approval_request", {"reason": "A cancelled", "status": "CANCELLED"}),
            (event_b_strategy, ws_b, "strategy_release.published", "strategy_release", {"reason": "B release"}),
        )
        for event_id, workspace_id, event_type, aggregate_type, payload in event_rows:
            await conn.execute(
                text(
                    "INSERT INTO outbox_event (id, workspace_id, event_type, aggregate_type, aggregate_id, occurred_at, "
                    "correlation_id, idempotency_key, schema_version, payload, status, attempts, created_at) "
                    "VALUES (:id, :ws, :event_type, :aggregate_type, :aggregate_id, :now, :correlation, :key, 1, "
                    "CAST(:payload AS jsonb), 'PENDING', 0, :now)"
                ),
                {
                    "id": event_id,
                    "ws": workspace_id,
                    "event_type": event_type,
                    "aggregate_type": aggregate_type,
                    "aggregate_id": uuid4(),
                    "now": now,
                    "correlation": uuid4(),
                    "key": f"wp04f-{event_id.hex}",
                    "payload": json.dumps(payload),
                },
            )

    sender_a, sender_b = FakeSender(), FakeSender()
    worker_settings = AppSettings(
        app_env="local",
        process_role="signal-worker",
        signal_workspace_id=ws_a,
        owner_notification_workspace_ids=f"{ws_a},{ws_b}",
        signal_worker_local_recording_sender=True,
    )
    senders = {ws_a: sender_a, ws_b: sender_b}
    consumers = [
        OperationalAlertOutboxConsumer(
            worker_sessions,
            sender=senders[workspace_id],
            workspace_id=workspace_id,
            admin_base_url="https://admin.example.test",
            admin_allowed_hosts=("admin.example.test",),
            now_provider=lambda: now,
        )
        for workspace_id in worker_settings.owner_notification_workspaces
    ]
    sent_a, sent_b = await asyncio.gather(*(consumer.tick() for consumer in consumers))
    assert sent_a.sent == 4 and sent_a.manifests_created == 2, sent_a
    assert sent_b.sent == 1 and sent_b.manifests_created == 1, sent_b
    assert {chat for chat, _ in sender_a.messages} == {91001, 91002}
    assert {chat for chat, _ in sender_b.messages} == {92001}
    body_a = "\n".join(body for _, body in sender_a.messages)
    body_b = "\n".join(body for _, body in sender_b.messages)
    assert str(event_a_runtime) in body_a and str(event_a_approval) in body_a
    assert str(event_b_strategy) not in body_a and str(event_a_history) not in body_a
    assert str(event_b_strategy) in body_b
    assert str(event_a_runtime) not in body_b and str(event_a_approval) not in body_b
    assert "https://admin.example.test/admin/notifications/" in body_a + body_b

    async with UnitOfWork(web_sessions, workspace_id=ws_a, actor_membership_id=member_a1, snapshot_read_only=True) as unit:
        own_a = await get_owner_notification(unit.session, workspace_id=ws_a, membership_id=member_a1, event_id=event_a_runtime)
        cross_a = await get_owner_notification(unit.session, workspace_id=ws_a, membership_id=member_a1, event_id=event_b_strategy)
        assert own_a is not None and own_a["delivery_status"] == "SENT"
        assert cross_a is None
    async with UnitOfWork(web_sessions, workspace_id=ws_b, actor_membership_id=member_b, snapshot_read_only=True) as unit:
        own_b = await get_owner_notification(unit.session, workspace_id=ws_b, membership_id=member_b, event_id=event_b_strategy)
        cross_b = await get_owner_notification(unit.session, workspace_id=ws_b, membership_id=member_b, event_id=event_a_runtime)
        assert own_b is not None and own_b["delivery_status"] == "SENT"
        assert cross_b is None

    async with seed_sessions() as session:
        await session.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        history = await session.scalar(select(OutboxEvent).where(OutboxEvent.id == event_a_history))
        assert history is not None and history.status == "PENDING"
        history_manifests = (await session.scalars(select(OwnerNotificationRecipientManifest).where(OwnerNotificationRecipientManifest.outbox_event_id == event_a_history))).all()
        history_deliveries = (await session.scalars(select(OwnerNotificationDelivery).where(OwnerNotificationDelivery.outbox_event_id == event_a_history))).all()
        assert history_manifests == [] and history_deliveries == []

    await seed_engine.dispose()
    await worker_engine.dispose()
    await web_engine.dispose()
    print(json.dumps({"ok": True, "workspace_a_pushes": sent_a.sent, "workspace_b_pushes": sent_b.sent}))

asyncio.run(main())
"""

    try:
        subprocess.run(
            [*compose, "up", "--detach", "--wait", "--wait-timeout", "180", "postgres"],
            env=env,
            cwd=repo_root,
            check=True,
        )
        subprocess.run(
            [*compose, "run", "--rm", "--no-deps", "db-provisioner"],
            env=env,
            cwd=repo_root,
            check=True,
        )
        subprocess.run(
            [
                *compose,
                "run",
                "--rm",
                "--no-deps",
                "-T",
                *mounts,
                "migrator",
                "alembic",
                "upgrade",
                "head",
            ],
            env=env,
            cwd=repo_root,
            check=True,
        )
        heads = subprocess.run(
            [*compose, "run", "--rm", "--no-deps", "-T", *mounts, "migrator", "alembic", "heads"],
            env=env,
            cwd=repo_root,
            check=True,
            capture_output=True,
            text=True,
        )
        assert heads.stdout.strip() == "o1b2c3d4e5f6 (head)", heads.stdout
        subprocess.run(
            [*compose, "run", "--rm", "--no-deps", "-T", *mounts, "migrator", "alembic", "check"],
            env=env,
            cwd=repo_root,
            check=True,
        )
        result = subprocess.run(
            [
                *compose,
                "run",
                "--rm",
                "--no-deps",
                "-T",
                *mounts,
                "migrator",
                "python",
                "-c",
                drill,
            ],
            env=env,
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + "\n" + result.stderr
        assert '"ok": true' in result.stdout, result.stdout
    finally:
        subprocess.run(
            [*compose, "down", "-v", "--remove-orphans"],
            env=env,
            cwd=repo_root,
            check=False,
        )
