"""Compose E2E cho approval → Owner Telegram workspace-scoped (CRY-482)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from scripts.docker_image import build_image_reference, ensure_image_available


def test_owner_approval_lifecycle_pushes_only_allowlisted_events_e2e() -> None:
    """Approval chạy qua role DB thật; fake sender chỉ nhận 5 loại push được phép."""
    repo_root = Path(__file__).resolve().parents[2]
    subprocess.run(
        [sys.executable, "scripts/prepare_local_secrets.py"],
        check=True,
        cwd=repo_root,
        capture_output=True,
    )
    project = f"crypidian-cry482-approval-{uuid4().hex[:10]}"
    image = build_image_reference(repo_root)
    ensure_image_available(repo_root, image)
    env = os.environ | {"CRYPIDIAN_APP_IMAGE": image}
    base_cmd = [
        "docker",
        "compose",
        "--profile",
        "paper",
        "--profile",
        "signal",
        "--project-name",
        project,
        "-f",
        "compose.yaml",
    ]

    seed_script = r"""
import asyncio, json, os
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4
from sqlalchemy import text
from trading_bot.adapters.database.engine import create_database_engine, database_url_from_secret

async def main():
    url = database_url_from_secret(
        username=os.environ["TRADING_BOT_DATABASE_USER"],
        password_file=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]),
        host=os.environ.get("TRADING_BOT_DATABASE_HOST", "postgres"),
        database=os.environ.get("TRADING_BOT_DATABASE_NAME", "crypidian"),
    )
    engine = create_database_engine(url)
    ws, owner_user, owner_member, maker_user, maker_member, binding_id = (
        uuid4(), uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    )
    now = datetime.now(UTC)
    slug = f"cry482-{ws.hex[:10]}"
    async with engine.begin() as conn:
        await conn.execute(
            text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws)}
        )
        await conn.execute(
            text(
                "INSERT INTO workspace (id, slug, name, mode, status) "
                "VALUES (:id, :slug, 'CRY-482 approval', 'PAPER', 'ACTIVE')"
            ),
            {"id": ws, "slug": slug},
        )
        await conn.execute(
            text(
                "INSERT INTO user_account (id, email_normalized, password_hash, status) "
                "VALUES (:owner, :owner_email, 'seed-hash', 'ACTIVE'), "
                "(:maker, :maker_email, 'seed-hash', 'ACTIVE')"
            ),
            {
                "owner": owner_user,
                "owner_email": f"owner-{slug}@test.local",
                "maker": maker_user,
                "maker_email": f"maker-{slug}@test.local",
            },
        )
        await conn.execute(
            text(
                "INSERT INTO user_membership (id, workspace_id, user_id, status) "
                "VALUES (:owner_member, :ws, :owner, 'ACTIVE'), "
                "(:maker_member, :ws, :maker, 'ACTIVE')"
            ),
            {
                "owner_member": owner_member,
                "maker_member": maker_member,
                "ws": ws,
                "owner": owner_user,
                "maker": maker_user,
            },
        )
        await conn.execute(
            text(
                "INSERT INTO role_binding (id, workspace_id, membership_id, role) "
                "VALUES (:owner_role, :ws, :owner_member, 'owner'), "
                "(:maker_role, :ws, :maker_member, 'strategy_admin')"
            ),
            {
                "owner_role": uuid4(),
                "maker_role": uuid4(),
                "ws": ws,
                "owner_member": owner_member,
                "maker_member": maker_member,
            },
        )
        await conn.execute(
            text(
                "INSERT INTO telegram_binding "
                "(id, workspace_id, membership_id, telegram_user_id, verified_at) "
                "VALUES (:id, :ws, :member, '918244', :verified_at)"
            ),
            {"id": binding_id, "ws": ws, "member": owner_member, "verified_at": now},
        )
    await engine.dispose()
    print(json.dumps({
        "workspace_id": str(ws),
        "owner_user_id": str(owner_user),
        "owner_membership_id": str(owner_member),
        "maker_user_id": str(maker_user),
        "maker_membership_id": str(maker_member),
    }))

asyncio.run(main())
"""

    admin_script = r"""
import asyncio, json, os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker
from trading_bot.adapters.database.engine import create_database_engine, database_url_from_secret
from trading_bot.adapters.database.models import ApprovalRequest
from trading_bot.admin.approval_service import ApprovalError, ApprovalService, ApprovalTarget
from trading_bot.application.outbox import UnitOfWork
from trading_bot.auth.policy import Principal, Role
from trading_bot.domain.approvals import ApprovalDecision

async def main():
    url = database_url_from_secret(
        username=os.environ["TRADING_BOT_DATABASE_USER"],
        password_file=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]),
        host=os.environ.get("TRADING_BOT_DATABASE_HOST", "postgres"),
        database=os.environ.get("TRADING_BOT_DATABASE_NAME", "crypidian"),
    )
    engine = create_database_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    ws = UUID(os.environ["CRY482_WORKSPACE_ID"])
    maker_user = UUID(os.environ["CRY482_MAKER_USER_ID"])
    maker_member = UUID(os.environ["CRY482_MAKER_MEMBERSHIP_ID"])
    owner_user = UUID(os.environ["CRY482_OWNER_USER_ID"])
    owner_member = UUID(os.environ["CRY482_OWNER_MEMBERSHIP_ID"])
    now = datetime.now(UTC)
    maker = Principal(
        user_id=maker_user, membership_id=maker_member, workspace_id=ws,
        roles=frozenset({Role.STRATEGY_ADMIN}), mfa_verified_at=now,
    )
    owner = Principal(
        user_id=owner_user, membership_id=owner_member, workspace_id=ws,
        roles=frozenset({Role.OWNER}), mfa_verified_at=now,
    )
    service = ApprovalService(sessions, clock=lambda: now, require_step_up=False)

    async def request(revision: int):
        return await service.create_request(
            maker,
            ApprovalTarget(
                action="settings.publish",
                subject_type="workspace_settings_version",
                subject_id=uuid4(),
                expected_revision=revision,
            ),
            "Owner notification E2E",
        )

    approved = await request(1)
    await service.decide_request(owner, approved.id, ApprovalDecision.APPROVE, "Đồng ý")
    async with UnitOfWork(sessions, workspace_id=ws, actor_membership_id=maker_member) as unit:
        await service.consume_request(
            unit.session, maker, approved.id, "settings.publish",
            ("workspace_settings_version", approved.subject_id), 1,
        )

    rejected = await request(2)
    await service.decide_request(owner, rejected.id, ApprovalDecision.REJECT, "Từ chối")

    cancelled = await request(3)
    await service.cancel_request(maker, cancelled.id, "Rút lại")

    expired = await request(4)
    async with UnitOfWork(sessions, workspace_id=ws, actor_membership_id=maker_member) as unit:
        record = await unit.session.scalar(
            select(ApprovalRequest).where(
                ApprovalRequest.workspace_id == ws, ApprovalRequest.id == expired.id
            )
        )
        assert record is not None
        record.expires_at = now - timedelta(seconds=1)
    try:
        await service.decide_request(owner, expired.id, ApprovalDecision.APPROVE, "Quá hạn")
    except ApprovalError as error:
        assert error.code == "APPROVAL_EXPIRED"
    else:
        raise AssertionError("Yêu cầu đã hết hạn phải bị từ chối")

    stale = await request(5)
    await service.decide_request(owner, stale.id, ApprovalDecision.APPROVE, "Duyệt trước")
    try:
        async with UnitOfWork(sessions, workspace_id=ws, actor_membership_id=maker_member) as unit:
            await service.consume_request(
                unit.session, maker, stale.id, "settings.publish",
                ("workspace_settings_version", stale.subject_id), 99,
            )
    except ApprovalError as error:
        assert error.code == "APPROVAL_STALE"
    else:
        raise AssertionError("Sai revision phải làm approval stale")

    await engine.dispose()
    print("CRY482_ADMIN_APPROVALS_OK")

asyncio.run(main())
"""

    worker_script = r"""
import asyncio, os
from pathlib import Path
from uuid import UUID
from trading_bot.adapters.database.engine import create_database_engine, database_url_from_secret
from sqlalchemy.ext.asyncio import async_sessionmaker
from trading_bot.application.operational_alert_outbox import OperationalAlertOutboxConsumer

class FakeSender:
    def __init__(self):
        self.messages = []
    async def send_message(
        self, chat_id, text_body, *, message_thread_id=None, reply_to_message_id=None
    ):
        self.messages.append((chat_id, text_body))
        return {"ok": True}

async def main():
    url = database_url_from_secret(
        username=os.environ["TRADING_BOT_DATABASE_USER"],
        password_file=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]),
        host=os.environ.get("TRADING_BOT_DATABASE_HOST", "postgres"),
        database=os.environ.get("TRADING_BOT_DATABASE_NAME", "crypidian"),
    )
    engine = create_database_engine(url)
    sender = FakeSender()
    consumer = OperationalAlertOutboxConsumer(
        async_sessionmaker(engine, expire_on_commit=False),
        sender=sender,
        workspace_id=UUID(os.environ["CRY482_WORKSPACE_ID"]),
        admin_base_url="https://admin.example.test",
        admin_allowed_hosts=("admin.example.test",),
    )
    summary = await consumer.process_owner_deliveries_once(limit=100)
    assert summary.claimed == 10, summary
    assert summary.sent == 10, summary
    assert len(sender.messages) == 10
    assert all(chat_id == 918244 for chat_id, _ in sender.messages)
    body = "\n".join(text for _, text in sender.messages)
    for title in (
        "Yêu cầu phê duyệt mới",
        "Yêu cầu đã được phê duyệt",
        "Yêu cầu đã bị từ chối",
        "Yêu cầu phê duyệt đã được sử dụng",
        "Yêu cầu phê duyệt đã lỗi thời",
    ):
        assert title in body, title
    assert "đã được hủy" not in body
    assert "đã hết hạn" not in body
    assert "https://admin.example.test/admin/notifications/" in body
    await engine.dispose()
    print("CRY482_FAKE_TELEGRAM_OK")

asyncio.run(main())
"""

    verify_script = r"""
import asyncio, json, os
from pathlib import Path
from uuid import UUID
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker
from trading_bot.adapters.database.engine import create_database_engine, database_url_from_secret
from trading_bot.adapters.database.models import (
    OutboxEvent, OwnerNotificationDelivery, OwnerNotificationRecipientManifest,
)

async def main():
    url = database_url_from_secret(
        username=os.environ["TRADING_BOT_DATABASE_USER"],
        password_file=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]),
        host=os.environ.get("TRADING_BOT_DATABASE_HOST", "postgres"),
        database=os.environ.get("TRADING_BOT_DATABASE_NAME", "crypidian"),
    )
    engine = create_database_engine(url)
    ws = UUID(os.environ["CRY482_WORKSPACE_ID"])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session:
        await session.execute(
            text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws)}
        )
        events = (
            await session.scalars(
                select(OutboxEvent).where(
                    OutboxEvent.workspace_id == ws,
                    OutboxEvent.event_type.like("approval.%"),
                )
            )
        ).all()
        counts = {}
        for event in events:
            counts[event.event_type] = counts.get(event.event_type, 0) + 1
            assert event.payload["workspace_id"] == str(ws)
            assert "payload_hash" not in event.payload and "diff" not in event.payload
        assert counts == {
            "approval.requested": 5,
            "approval.approved": 2,
            "approval.consumed": 1,
            "approval.rejected": 1,
            "approval.cancelled": 1,
            "approval.expired": 1,
            "approval.stale": 1,
        }, counts
        assert all(
            event.status
            == (
                "PENDING"
                if event.event_type in {"approval.cancelled", "approval.expired"}
                else "DELIVERED"
            )
            for event in events
        )
        push_ids = [
            event.id
            for event in events
            if event.event_type not in {"approval.cancelled", "approval.expired"}
        ]
        history_ids = [
            event.id
            for event in events
            if event.event_type in {"approval.cancelled", "approval.expired"}
        ]
        deliveries = (
            await session.scalars(
                select(OwnerNotificationDelivery).where(
                    OwnerNotificationDelivery.workspace_id == ws,
                    OwnerNotificationDelivery.outbox_event_id.in_(push_ids),
                )
            )
        ).all()
        manifests = (
            await session.scalars(
                select(OwnerNotificationRecipientManifest).where(
                    OwnerNotificationRecipientManifest.workspace_id == ws,
                    OwnerNotificationRecipientManifest.outbox_event_id.in_(push_ids),
                )
            )
        ).all()
        assert len(deliveries) == len(manifests) == 10
        assert all(delivery.state == "SENT" for delivery in deliveries)
        assert (await session.scalars(
            select(OwnerNotificationDelivery.id).where(
                OwnerNotificationDelivery.workspace_id == ws,
                OwnerNotificationDelivery.outbox_event_id.in_(history_ids),
            )
        )).all() == []
        assert (await session.scalars(
            select(OwnerNotificationRecipientManifest.id).where(
                OwnerNotificationRecipientManifest.workspace_id == ws,
                OwnerNotificationRecipientManifest.outbox_event_id.in_(history_ids),
            )
        )).all() == []
    await engine.dispose()
    print(json.dumps({"ok": True, "events": len(events), "deliveries": len(deliveries)}))

asyncio.run(main())
"""

    ensure_image_available(repo_root, image)
    try:
        subprocess.run(
            [*base_cmd, "up", "-d", "--wait", "postgres"],
            cwd=repo_root,
            env=env,
            check=True,
        )
        subprocess.run(
            [*base_cmd, "run", "--rm", "--no-deps", "db-provisioner"],
            cwd=repo_root,
            env=env,
            check=True,
        )
        subprocess.run(
            [*base_cmd, "run", "--rm", "--no-deps", "migrator", "alembic", "upgrade", "head"],
            cwd=repo_root,
            env=env,
            check=True,
        )
        seed_result = subprocess.run(
            [*base_cmd, "run", "--rm", "--no-deps", "migrator", "python", "-c", seed_script],
            cwd=repo_root,
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert seed_result.returncode == 0, seed_result.stdout + "\n" + seed_result.stderr
        seed = json.loads(seed_result.stdout.strip().splitlines()[-1])
        scope_env = [
            "-e",
            f"CRY482_WORKSPACE_ID={seed['workspace_id']}",
            "-e",
            f"CRY482_OWNER_USER_ID={seed['owner_user_id']}",
            "-e",
            f"CRY482_OWNER_MEMBERSHIP_ID={seed['owner_membership_id']}",
            "-e",
            f"CRY482_MAKER_USER_ID={seed['maker_user_id']}",
            "-e",
            f"CRY482_MAKER_MEMBERSHIP_ID={seed['maker_membership_id']}",
        ]
        admin_result = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                *scope_env,
                "admin-web",
                "python",
                "-c",
                admin_script,
            ],
            cwd=repo_root,
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert admin_result.returncode == 0, admin_result.stdout + "\n" + admin_result.stderr
        assert "CRY482_ADMIN_APPROVALS_OK" in admin_result.stdout
        worker_result = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                *scope_env[:2],
                "telegram-signal-worker",
                "python",
                "-c",
                worker_script,
            ],
            cwd=repo_root,
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert worker_result.returncode == 0, worker_result.stdout + "\n" + worker_result.stderr
        assert "CRY482_FAKE_TELEGRAM_OK" in worker_result.stdout
        verify_result = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                *scope_env[:2],
                "migrator",
                "python",
                "-c",
                verify_script,
            ],
            cwd=repo_root,
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert verify_result.returncode == 0, verify_result.stdout + "\n" + verify_result.stderr
        report = json.loads(verify_result.stdout.strip().splitlines()[-1])
        assert report == {"ok": True, "events": 12, "deliveries": 10}
    finally:
        subprocess.run(
            [*base_cmd, "down", "--volumes", "--remove-orphans"],
            cwd=repo_root,
            env=env,
            check=False,
            capture_output=True,
        )
