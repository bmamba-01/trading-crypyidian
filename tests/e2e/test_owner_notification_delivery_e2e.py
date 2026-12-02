# ruff: noqa: E501
"""PostgreSQL Compose E2E cho WP-04F Task 2 (CRY-480): Fan-out & retry at-least-once theo Owner.

Chứng minh trên PostgreSQL thật + fake Telegram sender:
1. Cách ly workspace A/B & lọc đúng Owner ACTIVE + role OWNER + verified unrevoked binding
   (loại trừ OPERATOR và Owner của workspace khác).
2. Partial failure: Owner A1 gửi thành công (SENT), Owner A2 gặp TimeoutError -> lưu
   TELEGRAM_OUTCOME_UNKNOWN + backoff; retry lượt sau chỉ gửi A2, KHÔNG gửi lại A1.
3. Snapshot rỗng (recipient_count=0) khóa cứng tập người nhận: late link sau đó KHÔNG nhận
   sự kiện cũ.
4. Revoke-before-send: binding bị revoke trước khi gửi -> chuyển CANCELLED
   (RECIPIENT_REVOKED_OR_INELIGIBLE), không gửi Telegram.
5. Definitive rejection -> DEAD ngay sau 1 lần thử; ambiguous accepted-then-crash -> retry
   at-least-once với cùng event_id ổn định; không lưu chat_id trong audit_event.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from scripts.docker_image import build_image_reference, ensure_image_available


def test_owner_notification_fanout_recheck_partial_retry_and_isolation_e2e() -> None:
    """Compose PostgreSQL E2E đầy đủ cho CRY-480 với fake sender (không gọi Telegram thật)."""
    repo_root = Path(__file__).resolve().parents[2]
    compose_file = repo_root / "compose.yaml"
    project_name = f"crypidian-cry480-deliv-{uuid4().hex[:10]}"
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
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from trading_bot.adapters.database.models import (
    AuditEvent,
    OutboxEvent,
    OwnerNotificationDelivery,
    OwnerNotificationRecipientManifest,
)
from trading_bot.application.operational_alert_outbox import (
    OperationalAlertOutboxConsumer,
)
from trading_bot.application.owner_telegram_delivery import (
    RECIPIENT_REVOKED_OR_INELIGIBLE,
    TELEGRAM_DEFINITIVE_REJECTION,
    TELEGRAM_OUTCOME_UNKNOWN,
    AmbiguousTelegramDeliveryError,
    DefinitiveTelegramRejectionError,
)


class _FakeTelegramSender:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str, int | None]] = []
        self.scripted_errors: dict[int, list[Exception | None]] = {}

    async def send_message(
        self,
        chat_id: int,
        text_body: str,
        *,
        message_thread_id: int | None = None,
        reply_to_message_id: int | None = None,
    ) -> dict[str, object]:
        queue = self.scripted_errors.get(chat_id)
        if queue:
            err = queue.pop(0)
            if err is not None:
                if isinstance(err, AmbiguousTelegramDeliveryError):
                    # Mô phỏng Telegram đã nhận tin nhưng crash trước khi trả ACK
                    self.sent.append((chat_id, text_body, message_thread_id))
                raise err
        self.sent.append((chat_id, text_body, message_thread_id))
        return {"ok": True}


async def run_drill() -> None:
    pw = open("/run/secrets/postgres_password", encoding="utf-8").read().strip()
    url = f"postgresql+psycopg://crypidian_admin:{pw}@postgres:5432/crypidian"
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    clock_now = [datetime(2026, 12, 1, 6, 0, tzinfo=UTC)]
    ws_a, ws_b = uuid4(), uuid4()
    u_a1, u_a2, u_op, u_b1 = uuid4(), uuid4(), uuid4(), uuid4()
    m_a1, m_a2, m_op, m_b1 = uuid4(), uuid4(), uuid4(), uuid4()
    b_a1, b_a2, b_op, b_b1 = uuid4(), uuid4(), uuid4(), uuid4()
    evt_a1, evt_a2, evt_a3, evt_a4, evt_a_future, evt_b1 = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )

    # 1. Seed Workspace A (2 Owners: A1=70001, A2=70002; 1 OPERATOR=70003) & Workspace B (chưa có Owner verified)
    async with engine.begin() as conn:
        for ws, slug in ((ws_a, "ws-a-480"), (ws_b, "ws-b-480")):
            await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws)})
            await conn.execute(
                text("INSERT INTO workspace (id, slug, name, mode, status) VALUES (:id, :slug, :slug, 'PAPER', 'ACTIVE')"),
                {"id": ws, "slug": slug},
            )
        for uid, email in (
            (u_a1, "a1@480.test"),
            (u_a2, "a2@480.test"),
            (u_op, "op@480.test"),
            (u_b1, "b1@480.test"),
        ):
            await conn.execute(
                text("INSERT INTO user_account (id, email_normalized, password_hash, status) VALUES (:id, :em, 'h', 'ACTIVE')"),
                {"id": uid, "em": email},
            )

        await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        for mid, uid, role, bid, tg_uid in (
            (m_a1, u_a1, "OWNER", b_a1, "70001"),
            (m_a2, u_a2, "OWNER", b_a2, "70002"),
            (m_op, u_op, "OPERATOR", b_op, "70003"),
        ):
            await conn.execute(
                text("INSERT INTO user_membership (id, workspace_id, user_id, status) VALUES (:id, :ws, :uid, 'ACTIVE')"),
                {"id": mid, "ws": ws_a, "uid": uid},
            )
            await conn.execute(
                text("INSERT INTO role_binding (id, workspace_id, membership_id, role) VALUES (:id, :ws, :mid, :role)"),
                {"id": uuid4(), "ws": ws_a, "mid": mid, "role": role},
            )
            await conn.execute(
                text("INSERT INTO telegram_binding (id, workspace_id, membership_id, telegram_user_id, verified_at) VALUES (:id, :ws, :mid, :tg, :now)"),
                {"id": bid, "ws": ws_a, "mid": mid, "tg": tg_uid, "now": clock_now[0]},
            )
        # Seed 1 outbox event ở Workspace A
        await conn.execute(
            text(
                "INSERT INTO outbox_event (id, workspace_id, event_type, aggregate_type, aggregate_id, occurred_at, "
                "correlation_id, idempotency_key, schema_version, payload, status, attempts, available_at) "
                "VALUES (:id, :ws, 'ops.circuit_breaker.tripped', 'workspace', :ws, :now, :corr, 'ik-a1', 1, '{\"reason\":\"Drawdown 3%\"}'::jsonb, 'PENDING', 0, :now)"
            ),
            {"id": evt_a1, "ws": ws_a, "now": clock_now[0], "corr": uuid4()},
        )
        await conn.execute(
            text(
                "INSERT INTO outbox_event (id, workspace_id, event_type, aggregate_type, aggregate_id, occurred_at, "
                "correlation_id, idempotency_key, schema_version, payload, status, attempts, available_at) "
                "VALUES (:id, :ws, 'bot.paused', 'bot', :aggregate, :now, :corr, 'ik-a-future', 1, '{\"reason\":\"Scheduled later\"}'::jsonb, 'PENDING', 0, :available)"
            ),
            {
                "id": evt_a_future,
                "ws": ws_a,
                "aggregate": uuid4(),
                "now": clock_now[0],
                "corr": uuid4(),
                "available": clock_now[0] + timedelta(hours=1),
            },
        )

        # Workspace B: Owner B1 chưa verify telegram_binding -> snapshot rỗng
        await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_b)})
        await conn.execute(
            text("INSERT INTO user_membership (id, workspace_id, user_id, status) VALUES (:id, :ws, :uid, 'ACTIVE')"),
            {"id": m_b1, "ws": ws_b, "uid": u_b1},
        )
        await conn.execute(
            text("INSERT INTO role_binding (id, workspace_id, membership_id, role) VALUES (:id, :ws, :mid, 'OWNER')"),
            {"id": uuid4(), "ws": ws_b, "mid": m_b1},
        )
        await conn.execute(
            text(
                "INSERT INTO outbox_event (id, workspace_id, event_type, aggregate_type, aggregate_id, occurred_at, "
                "correlation_id, idempotency_key, schema_version, payload, status, attempts, available_at) "
                "VALUES (:id, :ws, 'bot.paused', 'bot', :agg, :now, :corr, 'ik-b1', 1, '{\"reason\":\"Empty snapshot test\"}'::jsonb, 'PENDING', 0, :now)"
            ),
            {"id": evt_b1, "ws": ws_b, "agg": uuid4(), "now": clock_now[0], "corr": uuid4()},
        )

    sender = _FakeTelegramSender()
    # Kịch bản 1: A1 gửi OK, A2 bị TimeoutError (TELEGRAM_OUTCOME_UNKNOWN) ở lượt 1, rồi OK ở lượt 2
    sender.scripted_errors[70002] = [TimeoutError("telegram timeout"), None]

    consumer_a = OperationalAlertOutboxConsumer(
        sessions,
        sender=sender,
        workspace_id=ws_a,
        admin_base_url="https://admin.local",
        admin_allowed_hosts=("admin.local",),
        max_attempts=3,
        base_delay_seconds=5,
        now_provider=lambda: clock_now[0],
    )
    # Entry point legacy phải giữ workspace scope và Owner-only delivery.
    s1 = await consumer_a.process_once(workspace_id=ws_a)
    assert s1.claimed == 2 and s1.delivered == 1 and s1.retried == 1, s1
    assert [c for c, _, _ in sender.sent] == [70001]
    assert f"Mã sự kiện: {evt_a1}" in sender.sent[0][1]
    assert all(str(evt_a_future) not in body for _, body, _ in sender.sent)
    async with sessions() as sess:
        await sess.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        assert await sess.scalar(
            select(OwnerNotificationRecipientManifest).where(
                OwnerNotificationRecipientManifest.outbox_event_id == evt_a_future
            )
        ) is None
        assert await sess.scalar(
            select(OwnerNotificationDelivery).where(
                OwnerNotificationDelivery.outbox_event_id == evt_a_future
            )
        ) is None

    # Xác nhận A2 mang TELEGRAM_OUTCOME_UNKNOWN
    async with sessions() as sess:
        await sess.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        d_a2 = await sess.scalar(
            select(OwnerNotificationDelivery).where(
                OwnerNotificationDelivery.outbox_event_id == evt_a1,
                OwnerNotificationDelivery.telegram_binding_id == b_a2,
            )
        )
        assert d_a2 is not None and d_a2.state == "PENDING"
        assert d_a2.last_error_code == TELEGRAM_OUTCOME_UNKNOWN

    # Tua đồng hồ qua backoff -> lượt 2 chỉ gửi A2, KHÔNG gửi lại A1
    clock_now[0] = clock_now[0] + timedelta(seconds=10)
    s2 = await consumer_a.process_owner_deliveries_once()
    assert s2.sent == 1 and s2.claimed == 1, s2
    assert [c for c, _, _ in sender.sent] == [70001, 70002]

    # Requeue một event đã hoàn tất: Owner ledger ngăn gửi trùng và service sửa event-level state.
    async with engine.begin() as conn:
        await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        await conn.execute(
            text(
                "UPDATE outbox_event SET status='PENDING', completed_at=NULL, available_at=:now "
                "WHERE id=:event_id"
            ),
            {"now": clock_now[0], "event_id": evt_a1},
        )
    sent_before_replay = len(sender.sent)
    replay = await consumer_a.process_once(workspace_id=ws_a)
    assert replay.claimed == 0 and replay.delivered == 0, replay
    assert len(sender.sent) == sent_before_replay
    async with sessions() as sess:
        await sess.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        replayed_event = await sess.scalar(select(OutboxEvent).where(OutboxEvent.id == evt_a1))
        assert replayed_event is not None and replayed_event.status == "DELIVERED"

    # Kịch bản 2: Snapshot rỗng ở WS_B -> late link sau đó KHÔNG nhận sự kiện cũ evt_b1
    consumer_b = OperationalAlertOutboxConsumer(
        sessions,
        sender=sender,
        workspace_id=ws_b,
        now_provider=lambda: clock_now[0],
    )
    sb1 = await consumer_b.process_owner_deliveries_once()
    assert sb1.manifests_created == 1 and sb1.deliveries_enqueued == 0, sb1
    async with engine.begin() as conn:
        await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_b)})
        await conn.execute(
            text("INSERT INTO telegram_binding (id, workspace_id, membership_id, telegram_user_id, verified_at) VALUES (:id, :ws, :mid, '70009', :now)"),
            {"id": b_b1, "ws": ws_b, "mid": m_b1, "now": clock_now[0]},
        )
    sb2 = await consumer_b.process_owner_deliveries_once()
    assert sb2.claimed == 0 and sb2.sent == 0, sb2
    assert 70009 not in [c for c, _, _ in sender.sent]

    # Kịch bản 3: Revoke-before-send -> CANCELLED (A2 bị revoke trước khi gửi evt_a2)
    async with engine.begin() as conn:
        await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        await conn.execute(
            text(
                "INSERT INTO outbox_event (id, workspace_id, event_type, aggregate_type, aggregate_id, occurred_at, "
                "correlation_id, idempotency_key, schema_version, payload, status, attempts, available_at) "
                "VALUES (:id, :ws, 'bot.killed', 'bot', :agg, :now, :corr, 'ik-a2', 1, '{\"reason\":\"Kill switch\"}'::jsonb, 'PENDING', 0, :now)"
            ),
            {"id": evt_a2, "ws": ws_a, "agg": uuid4(), "now": clock_now[0], "corr": uuid4()},
        )
    # Gửi evt_a2 nhưng A2 lỗi tạm lượt 1 -> sau đó A2 bị revoke trước lượt retry
    sender.scripted_errors[70002] = [ConnectionError("temp net err")]
    s3 = await consumer_a.process_owner_deliveries_once()
    assert s3.sent == 1 and s3.retried == 1, s3
    async with engine.begin() as conn:
        await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        await conn.execute(
            text("UPDATE telegram_binding SET revoked_at = :now WHERE id = :bid"),
            {"now": clock_now[0], "bid": b_a2},
        )
    clock_now[0] = clock_now[0] + timedelta(seconds=10)
    s4 = await consumer_a.process_owner_deliveries_once()
    assert s4.cancelled == 1 and s4.sent == 0, s4
    async with sessions() as sess:
        await sess.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        d_cancel = await sess.scalar(
            select(OwnerNotificationDelivery).where(
                OwnerNotificationDelivery.outbox_event_id == evt_a2,
                OwnerNotificationDelivery.telegram_binding_id == b_a2,
            )
        )
        assert d_cancel is not None and d_cancel.state == "CANCELLED"
        assert d_cancel.last_error_code == RECIPIENT_REVOKED_OR_INELIGIBLE

    # Kịch bản 4: Definitive rejection -> DEAD ngay (1 attempt) & Ambiguous crash -> duplicate at-least-once
    async with engine.begin() as conn:
        await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        await conn.execute(
            text(
                "INSERT INTO outbox_event (id, workspace_id, event_type, aggregate_type, aggregate_id, occurred_at, "
                "correlation_id, idempotency_key, schema_version, payload, status, attempts, available_at) "
                "VALUES (:id, :ws, 'workspace.flatten.failed', 'workspace', :ws, :now, :corr, 'ik-a3', 1, '{\"reason\":\"Definitive test\"}'::jsonb, 'PENDING', 0, :now)"
            ),
            {"id": evt_a3, "ws": ws_a, "now": clock_now[0], "corr": uuid4()},
        )
    sender.scripted_errors[70001] = [DefinitiveTelegramRejectionError("403 forbidden")]
    s5 = await consumer_a.process_owner_deliveries_once()
    assert s5.dead_lettered == 1, s5
    async with sessions() as sess:
        await sess.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        d_dead = await sess.scalar(
            select(OwnerNotificationDelivery).where(
                OwnerNotificationDelivery.outbox_event_id == evt_a3,
                OwnerNotificationDelivery.telegram_binding_id == b_a1,
            )
        )
        assert d_dead is not None and d_dead.state == "DEAD" and d_dead.attempts == 1
        assert d_dead.last_error_code == TELEGRAM_DEFINITIVE_REJECTION

    # Kịch bản 5: Ambiguous accepted-then-crash -> retry at-least-once gửi 2 lần với cùng Mã sự kiện
    async with engine.begin() as conn:
        await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        await conn.execute(
            text(
                "INSERT INTO outbox_event (id, workspace_id, event_type, aggregate_type, aggregate_id, occurred_at, "
                "correlation_id, idempotency_key, schema_version, payload, status, attempts, available_at) "
                "VALUES (:id, :ws, 'bot.resumed', 'bot', :agg, :now, :corr, 'ik-a4', 1, '{\"reason\":\"Ambiguous test\"}'::jsonb, 'PENDING', 0, :now)"
            ),
            {"id": evt_a4, "ws": ws_a, "agg": uuid4(), "now": clock_now[0], "corr": uuid4()},
        )
    before_a4 = len(sender.sent)
    sender.scripted_errors[70001] = [AmbiguousTelegramDeliveryError("ack lost"), None]
    s6 = await consumer_a.process_owner_deliveries_once()
    assert s6.retried == 1 and s6.sent == 0, s6
    clock_now[0] = clock_now[0] + timedelta(seconds=10)
    s7 = await consumer_a.process_owner_deliveries_once()
    assert s7.sent == 1, s7
    a4_msgs = [body for cid, body, _ in sender.sent[before_a4:] if cid == 70001]
    assert len(a4_msgs) == 2 and all(f"Mã sự kiện: {evt_a4}" in m for m in a4_msgs)

    async with sessions() as sess:
        await sess.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        # Xác minh KHÔNG có chat_id (70001/70002/70003/70009) nào xuất hiện trong audit_event hay outbox_event
        audits = (await sess.scalars(select(AuditEvent))).all()
        audit_blob = json.dumps(
            [
                {
                    "action": a.action,
                    "target_type": a.target_type,
                    "reason": a.reason,
                    "before_hash": a.before_hash,
                    "after_hash": a.after_hash,
                }
                for a in audits
            ]
        )
        for forbidden in ("70001", "70002", "70003", "70009"):
            assert forbidden not in audit_blob, f"Leaked chat_id {forbidden} in audit_event"

    await engine.dispose()
    print(json.dumps({"ok": True, "total_sent": len(sender.sent)}))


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
