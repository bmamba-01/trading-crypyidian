"""CRY-482 E2E: Approval SEC-21 notification lifecycle, history-only và signal-worker RLS trên PostgreSQL Compose."""
# ruff: noqa: E501

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

from scripts.docker_image import build_image_reference, ensure_image_available


def test_owner_approval_notification_lifecycle_e2e() -> None:
    repo_root = Path(__file__).parents[2]
    subprocess.run(
        [sys.executable, "scripts/prepare_local_secrets.py"],
        check=True,
        cwd=repo_root,
        capture_output=True,
    )
    project = f"crypidian-cry482-e2e-{uuid.uuid4().hex[:10]}"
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

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from trading_bot.adapters.database.models import (
    OutboxEvent,
    OwnerNotificationDelivery,
    OwnerNotificationRecipientManifest,
)
from trading_bot.admin.approval_service import ApprovalError, ApprovalService, ApprovalTarget
from trading_bot.application.operational_alert_outbox import (
    HISTORY_ONLY_ALERT_EVENT_TYPES,
    TELEGRAM_PUSH_ALERT_EVENT_TYPES,
    OperationalAlertOutboxConsumer,
)
from trading_bot.application.outbox import UnitOfWork
from trading_bot.auth.policy import Principal, Role
from trading_bot.domain.approvals import ApprovalDecision


class _FakeSender:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.sent: list[tuple[int, str]] = []

    async def send_message(
        self,
        chat_id: int,
        text_body: str,
        *,
        message_thread_id: int | None = None,
        reply_to_message_id: int | None = None,
    ) -> dict[str, object]:
        if self.fail:
            raise ConnectionError("telegram down")
        self.sent.append((chat_id, text_body))
        return {"ok": True}


async def run_drill() -> None:
    pw = open("/run/secrets/postgres_password", encoding="utf-8").read().strip()
    seed_url = f"postgresql+psycopg://crypidian_admin:{pw}@postgres:5432/crypidian"
    web_pw = open("/run/secrets/database_admin_web_password", encoding="utf-8").read().strip()
    web_url = f"postgresql+psycopg://crypidian_admin_web:{web_pw}@postgres:5432/crypidian"
    worker_pw = open("/run/secrets/database_signal_worker_password", encoding="utf-8").read().strip()
    worker_url = f"postgresql+psycopg://crypidian_signal_worker:{worker_pw}@postgres:5432/crypidian"

    seed_engine = create_async_engine(seed_url)
    web_engine = create_async_engine(web_url)
    worker_engine = create_async_engine(worker_url)
    seed_sessions = async_sessionmaker(seed_engine, expire_on_commit=False)
    web_sessions = async_sessionmaker(web_engine, expire_on_commit=False)
    worker_sessions = async_sessionmaker(worker_engine, expire_on_commit=False)

    clock_now = [datetime(2026, 12, 2, 2, 0, tzinfo=UTC)]
    ws_a, ws_b = uuid4(), uuid4()
    u_maker, u_checker, u_b = uuid4(), uuid4(), uuid4()
    m_maker, m_checker, m_b = uuid4(), uuid4(), uuid4()
    b_maker, b_b = uuid4(), uuid4()

    async with seed_engine.begin() as conn:
        for ws, slug in ((ws_a, "ws-482-a"), (ws_b, "ws-482-b")):
            await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws)})
            await conn.execute(
                text("INSERT INTO workspace (id, slug, name, mode, status) VALUES (:id, :slug, :slug, 'PAPER', 'ACTIVE')"),
                {"id": ws, "slug": slug},
            )
        for uid, em in ((u_maker, "m@482.test"), (u_checker, "c@482.test"), (u_b, "b@482.test")):
            await conn.execute(
                text("INSERT INTO user_account (id, email_normalized, password_hash, status) VALUES (:id, :em, 'h', 'ACTIVE')"),
                {"id": uid, "em": em},
            )
        await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        for mid, uid in ((m_maker, u_maker), (m_checker, u_checker)):
            await conn.execute(
                text("INSERT INTO user_membership (id, workspace_id, user_id, status) VALUES (:id, :ws, :uid, 'ACTIVE')"),
                {"id": mid, "ws": ws_a, "uid": uid},
            )
            await conn.execute(
                text("INSERT INTO role_binding (id, workspace_id, membership_id, role) VALUES (:id, :ws, :mid, 'owner')"),
                {"id": uuid4(), "ws": ws_a, "mid": mid},
            )
        await conn.execute(
            text("INSERT INTO telegram_binding (id, workspace_id, membership_id, telegram_user_id, verified_at) VALUES (:id, :ws, :mid, '82001', :now)"),
            {"id": b_maker, "ws": ws_a, "mid": m_maker, "now": clock_now[0]},
        )

        await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_b)})
        await conn.execute(
            text("INSERT INTO user_membership (id, workspace_id, user_id, status) VALUES (:id, :ws, :uid, 'ACTIVE')"),
            {"id": m_b, "ws": ws_b, "uid": u_b},
        )
        await conn.execute(
            text("INSERT INTO role_binding (id, workspace_id, membership_id, role) VALUES (:id, :ws, :mid, 'owner')"),
            {"id": uuid4(), "ws": ws_b, "mid": m_b},
        )
        await conn.execute(
            text("INSERT INTO telegram_binding (id, workspace_id, membership_id, telegram_user_id, verified_at) VALUES (:id, :ws, :mid, '82002', :now)"),
            {"id": b_b, "ws": ws_b, "mid": m_b, "now": clock_now[0]},
        )

    maker = Principal(user_id=u_maker, membership_id=m_maker, workspace_id=ws_a, roles=frozenset({Role.OWNER}), mfa_verified_at=clock_now[0])
    checker = Principal(user_id=u_checker, membership_id=m_checker, workspace_id=ws_a, roles=frozenset({Role.OWNER}), mfa_verified_at=clock_now[0])
    svc = ApprovalService(web_sessions, clock=lambda: clock_now[0], require_step_up=False)

    # 1. Request -> Approve -> Consume
    s1 = uuid4()
    r1 = await svc.create_request(
        maker,
        ApprovalTarget(action="settings.publish", subject_type="workspace_settings_version", subject_id=s1, environment="LIVE", expected_revision=1),
        "Đề xuất 1 api_key=SECRET_482",
    )
    await svc.decide_request(checker, r1.id, ApprovalDecision.APPROVE, "Duyệt 1")
    async with UnitOfWork(web_sessions, workspace_id=ws_a, actor_membership_id=m_maker) as unit:
        await svc.consume_request(unit.session, maker, r1.id, "settings.publish", ("workspace_settings_version", s1), 1)

    # 2. Request -> Reject
    r2 = await svc.create_request(
        maker,
        ApprovalTarget(action="settings.publish", subject_type="workspace_settings_version", subject_id=uuid4(), environment="PAPER", expected_revision=1),
        "Đề xuất 2",
    )
    await svc.decide_request(checker, r2.id, ApprovalDecision.REJECT, "Từ chối 2")

    # 3. Request -> Cancel (history-only)
    r3 = await svc.create_request(
        maker,
        ApprovalTarget(action="settings.publish", subject_type="workspace_settings_version", subject_id=uuid4(), environment="PAPER", expected_revision=1),
        "Đề xuất 3",
    )
    await svc.cancel_request(maker, r3.id, "Hủy 3")

    # 4. Request -> Expire (history-only)
    r4 = await svc.create_request(
        maker,
        ApprovalTarget(action="settings.publish", subject_type="workspace_settings_version", subject_id=uuid4(), environment="PAPER", expected_revision=1),
        "Đề xuất 4",
    )
    clock_now[0] = clock_now[0] + timedelta(hours=25)
    try:
        await svc.decide_request(checker, r4.id, ApprovalDecision.APPROVE, "Hết hạn 4")
    except ApprovalError as err:
        assert err.code == "APPROVAL_EXPIRED"

    # 5. Request -> Approve -> Consume lệch revision -> STALE
    s5 = uuid4()
    r5 = await svc.create_request(
        maker,
        ApprovalTarget(action="settings.publish", subject_type="workspace_settings_version", subject_id=s5, environment="PAPER", expected_revision=1),
        "Đề xuất 5",
    )
    await svc.decide_request(checker, r5.id, ApprovalDecision.APPROVE, "Duyệt 5")
    async with UnitOfWork(web_sessions, workspace_id=ws_a, actor_membership_id=m_maker) as unit:
        try:
            await svc.consume_request(unit.session, maker, r5.id, "settings.publish", ("workspace_settings_version", s5), 99)
        except ApprovalError as err:
            assert err.code == "APPROVAL_STALE"

    # Outage Telegram không rollback approval đã commit
    outage_consumer = OperationalAlertOutboxConsumer(
        worker_sessions, sender=_FakeSender(fail=True), workspace_id=ws_a, max_attempts=3, base_delay_seconds=0
    )
    outage_res = await outage_consumer.process_owner_deliveries_once(limit=50)
    assert outage_res.sent == 0 and outage_res.retried > 0

    sender = _FakeSender(fail=False)
    ok_consumer = OperationalAlertOutboxConsumer(
        worker_sessions,
        sender=sender,
        workspace_id=ws_a,
        admin_base_url="https://admin.local",
        admin_allowed_hosts=("admin.local",),
        max_attempts=3,
        base_delay_seconds=0,
    )
    ok_res = await ok_consumer.process_owner_deliveries_once(limit=50)
    assert ok_res.sent == 10, ok_res  # 5 requested + 2 approved + 1 consumed + 1 rejected + 1 stale
    assert all(cid == 82001 for cid, _ in sender.sent)
    joined = "\n".join(txt for _, txt in sender.sent)
    assert "SECRET_482" not in joined and "[ĐÃ ẨN BÍ MẬT]" in joined
    assert "/admin/notifications/" in joined

    # Kiểm tra cancelled/expired có outbox history record nhưng KHÔNG có manifest/delivery
    async with seed_sessions() as sess:
        await sess.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        events = (await sess.scalars(select(OutboxEvent))).all()
        history_ids = {e.id for e in events if e.event_type in HISTORY_ONLY_ALERT_EVENT_TYPES}
        assert len(history_ids) == 2
        manifests = (await sess.scalars(select(OwnerNotificationRecipientManifest))).all()
        deliveries = (await sess.scalars(select(OwnerNotificationDelivery))).all()
        assert not (history_ids & {m.outbox_event_id for m in manifests})
        assert not (history_ids & {d.outbox_event_id for d in deliveries})
        # Kiểm tra signal_worker cũng không đọc được history-only event qua RLS
    async with worker_sessions() as wsess:
        await wsess.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        worker_visible = (await wsess.scalars(select(OutboxEvent))).all()
        assert all(e.event_type in TELEGRAM_PUSH_ALERT_EVENT_TYPES for e in worker_visible)

    await seed_engine.dispose()
    await web_engine.dispose()
    await worker_engine.dispose()
    print(json.dumps({"ok": True, "sent": len(sender.sent)}))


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
        payload = json.loads(res.stdout.strip().splitlines()[-1])
        assert payload["ok"] is True
        assert payload["sent"] == 10
    finally:
        subprocess.run(
            [*base_cmd, "down", "--volumes", "--remove-orphans"],
            env=env,
            cwd=repo_root,
            check=False,
            capture_output=True,
        )
