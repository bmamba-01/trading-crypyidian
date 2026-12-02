# ruff: noqa: E501
"""PostgreSQL Compose E2E nghiệm thu toàn diện WP-04F (CRY-485).

Chứng minh trên PostgreSQL thật với fake Telegram sender (0 request ra Telegram/Binance thật):
1. Fresh DB migration: `alembic upgrade head`, `alembic check`, `alembic heads` (1 head duy nhất).
2. Cách ly workspace A / B & vai trò Owner vs Operator qua `crypidian_signal_worker`:
   - Event workspace A (runtime, settings, risk, strategy, approval push) chỉ gửi tới Owner A1/A2.
   - Không bao giờ gửi tới Operator A hay Owner workspace B.
   - `approval.cancelled` (history-only) không tạo delivery và không gửi Telegram.
   - Partial retry: A2 gặp TimeoutError (`TELEGRAM_OUTCOME_UNKNOWN`), retry chỉ gửi lại A2.
   - Late link: Owner A3 liên kết sau khi snapshot đã chốt không nhận sự kiện cũ, chỉ nhận sự kiện mới.
   - Revoke-before-send: thu hồi binding A3 trước bước gửi -> `CANCELLED` (`RECIPIENT_REVOKED_OR_INELIGIBLE`).
   - Mọi tin nhắn Telegram đều chứa HTTPS deep link `/admin/notifications/{event_id}` và `Mã sự kiện: {event_id}`.
3. Cách ly đọc trên Admin Web (`crypidian_admin_web`) qua API và HTML:
   - Owner A1 đọc được API/HTML sự kiện A (kể cả `approval.cancelled` `HISTORY_ONLY`), không lộ `chat_id`.
   - Owner B đọc URL sự kiện A bị `404` + `Cache-Control: no-store`; danh sách của B không có sự kiện A.
   - Operator A bị `403` trên cả API và HTML.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from scripts.docker_image import build_image_reference, ensure_image_available


def test_owner_notification_workspace_scoped_acceptance_e2e() -> None:
    """Compose PostgreSQL E2E nghiệm thu WP-04F (migration + worker fake sender + admin-web RLS)."""
    repo_root = Path(__file__).resolve().parents[2]
    compose_file = repo_root / "compose.yaml"
    project_name = f"crypidian-cry485-e2e-{uuid4().hex[:10]}"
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

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from trading_bot.adapters.database.models import (
    OutboxEvent,
    OwnerNotificationDelivery,
    OwnerNotificationRecipientManifest,
)
from trading_bot.admin.owner_notifications_router import (
    _OWNER_READ_POLICY,
    html_router,
)
from trading_bot.admin.owner_notifications_router import (
    router as api_router,
)
from trading_bot.application.operational_alert_outbox import (
    OperationalAlertOutboxConsumer,
    enqueue_operational_alert,
)
from trading_bot.application.outbox import UnitOfWork
from trading_bot.application.owner_telegram_delivery import (
    RECIPIENT_REVOKED_OR_INELIGIBLE,
    TELEGRAM_OUTCOME_UNKNOWN,
)
from trading_bot.auth.policy import Principal, Role
from trading_bot.auth.router import current_identity
from trading_bot.auth.service import AuthIdentity


class _FakeTelegramSender:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []
        self.fail_once_rules: dict[int, str] = {}

    async def send_message(
        self,
        chat_id: int,
        text_body: str,
        *,
        message_thread_id: int | None = None,
    ) -> dict[str, object]:
        del message_thread_id
        needle = self.fail_once_rules.get(chat_id)
        if needle is not None and needle in text_body:
            self.fail_once_rules.pop(chat_id, None)
            raise TimeoutError("simulated ambiguous network timeout")
        self.sent.append((chat_id, text_body))
        return {"ok": True, "result": {"message_id": len(self.sent)}}


def _make_identity(user_id: UUID, membership_id: UUID, workspace_id: UUID, role: Role, email: str) -> AuthIdentity:
    return AuthIdentity(
        principal=Principal(
            user_id=user_id,
            membership_id=membership_id,
            workspace_id=workspace_id,
            roles=frozenset({role}),
            mfa_verified_at=datetime.now(UTC),
        ),
        email=email,
    )


def _build_web_app(identity_obj: AuthIdentity, web_sessions: object) -> FastAPI:
    app = FastAPI()
    templates = Jinja2Templates(directory="/app/src/trading_bot/templates")
    templates.env.filters.update(
        label_vi=lambda v: str(v),
        local_time=lambda v: str(v),
        number_vi=lambda v: str(v),
        number2_vi=lambda v: str(v),
        local_minute=lambda v: str(v),
        pnl_tone=lambda v: "neutral",
    )
    app.state.templates = templates
    app.state.session_factory = web_sessions
    app.mount("/static", StaticFiles(directory="/app/src/trading_bot/static"), name="static")
    app.include_router(api_router)
    app.include_router(html_router)
    app.dependency_overrides[current_identity] = lambda: identity_obj
    if _OWNER_READ_POLICY.dependency is not None:
        app.dependency_overrides[_OWNER_READ_POLICY.dependency] = lambda: identity_obj
    return app


async def run_drill() -> None:
    admin_pw = open("/run/secrets/postgres_password", encoding="utf-8").read().strip()
    worker_pw = open("/run/secrets/database_signal_worker_password", encoding="utf-8").read().strip()
    web_pw = open("/run/secrets/database_admin_web_password", encoding="utf-8").read().strip()

    seed_eng = create_async_engine(f"postgresql+psycopg://crypidian_admin:{admin_pw}@postgres:5432/crypidian")
    worker_eng = create_async_engine(f"postgresql+psycopg://crypidian_signal_worker:{worker_pw}@postgres:5432/crypidian")
    web_eng = create_async_engine(f"postgresql+psycopg://crypidian_admin_web:{web_pw}@postgres:5432/crypidian")

    seed_sessions = async_sessionmaker(seed_eng, expire_on_commit=False)
    worker_sessions = async_sessionmaker(worker_eng, expire_on_commit=False)
    web_sessions = async_sessionmaker(web_eng, expire_on_commit=False)

    t0 = datetime(2026, 12, 2, 3, 0, tzinfo=UTC)
    ws_a, ws_b = uuid4(), uuid4()
    u_a1, u_a2, u_a3, u_op, u_b = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    m_a1, m_a2, m_a3, m_op, m_b = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    b_a1, b_a2, b_a3, b_op, b_b = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()

    chat_a1, chat_a2, chat_a3, chat_op, chat_b = 10001, 10002, 10004, 10003, 20001

    async with seed_eng.begin() as conn:
        for ws, slug in ((ws_a, "ws-485-a"), (ws_b, "ws-485-b")):
            await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws)})
            await conn.execute(
                text("INSERT INTO workspace (id, slug, name, mode, status) VALUES (:id, :slug, :slug, 'PAPER', 'ACTIVE')"),
                {"id": ws, "slug": slug},
            )
        for uid, em in (
            (u_a1, "a1@485.test"),
            (u_a2, "a2@485.test"),
            (u_a3, "a3@485.test"),
            (u_op, "op@485.test"),
            (u_b, "b@485.test"),
        ):
            await conn.execute(
                text("INSERT INTO user_account (id, email_normalized, password_hash, status) VALUES (:id, :em, 'h', 'ACTIVE')"),
                {"id": uid, "em": em},
            )
        for mid, ws, uid, role in (
            (m_a1, ws_a, u_a1, "owner"),
            (m_a2, ws_a, u_a2, "owner"),
            (m_a3, ws_a, u_a3, "owner"),
            (m_op, ws_a, u_op, "operator"),
            (m_b, ws_b, u_b, "owner"),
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
        # Seed initial verified bindings for A1, A2, Operator A, Owner B (A3 is NOT linked yet!)
        for bid, ws, mid, chat in (
            (b_a1, ws_a, m_a1, chat_a1),
            (b_a2, ws_a, m_a2, chat_a2),
            (b_op, ws_a, m_op, chat_op),
            (b_b, ws_b, m_b, chat_b),
        ):
            await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws)})
            await conn.execute(
                text(
                    "INSERT INTO telegram_binding (id, workspace_id, membership_id, telegram_user_id, verified_at) "
                    "VALUES (:id, :ws, :mid, :tuid, :now)"
                ),
                {"id": bid, "ws": ws, "mid": mid, "tuid": str(chat), "now": t0},
            )

        # Seed 5 push events (1 per category) + 1 history-only event in Workspace A
        events_a_specs = [
            ("bot.paused", "bot_control", {"action": "bot.pause", "environment": "PAPER", "reason_code": "MANUAL"}),
            ("settings.published", "workspace_settings", {"action": "settings.publish", "environment": "PAPER"}),
            ("risk_appetite.published", "risk_appetite", {"action": "risk_appetite.save", "environment": "PAPER"}),
            ("strategy_release.published", "strategy_release", {"action": "strategy_release.publish", "environment": "PAPER"}),
            ("approval.requested", "approval_request", {"action": "settings.publish", "environment": "PAPER"}),
            ("approval.cancelled", "approval_request", {"action": "settings.publish", "environment": "PAPER"}),
        ]
        evt_ids_a: dict[str, UUID] = {}
        await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        for idx, (ev_type, agg_type, payload) in enumerate(events_a_specs):
            eid = uuid4()
            evt_ids_a[ev_type] = eid
            await conn.execute(
                text(
                    "INSERT INTO outbox_event (id, workspace_id, event_type, aggregate_type, aggregate_id, occurred_at, correlation_id, idempotency_key, schema_version, payload, available_at, status, attempts) "
                    "VALUES (:id, :ws, :et, :at, :aid, :occ, :cid, :ik, 1, CAST(:pl AS jsonb), :occ, 'PENDING', 0)"
                ),
                {
                    "id": eid,
                    "ws": ws_a,
                    "et": ev_type,
                    "at": agg_type,
                    "aid": uuid4(),
                    "occ": t0 + timedelta(seconds=idx),
                    "cid": uuid4(),
                    "ik": f"485-a-{idx}",
                    "pl": json.dumps(payload),
                },
            )

    # 1. Partial retry + push vs history-only on Workspace A
    sender = _FakeTelegramSender()
    sender.fail_once_rules[chat_a2] = str(evt_ids_a["bot.paused"])
    now1 = t0 + timedelta(seconds=10)
    clock = [now1]
    consumer = OperationalAlertOutboxConsumer(
        worker_sessions,
        sender=sender,
        workspace_id=ws_a,
        admin_base_url="https://admin.crypidian.vn",
        admin_allowed_hosts=("admin.crypidian.vn",),
        now_provider=lambda: clock[0],
    )

    await consumer.process_owner_deliveries_once(limit=20)
    # A1 got all 5 push events; A2 failed on the first event (bot.paused) and succeeded on the remaining 4
    sent_chats_pass1 = [c for c, _ in sender.sent]
    assert sent_chats_pass1.count(chat_a1) == 5
    assert sent_chats_pass1.count(chat_a2) == 4
    assert chat_op not in sent_chats_pass1
    assert chat_b not in sent_chats_pass1

    # Verify deep link & event_id in every sent message
    for _cid, body in sender.sent:
        assert "https://admin.crypidian.vn/admin/" in body
        assert "Mã sự kiện:" in body
    approval_msgs = [b for _c, b in sender.sent if str(evt_ids_a["approval.requested"]) in b]
    assert len(approval_msgs) == 2
    for body in approval_msgs:
        assert f"https://admin.crypidian.vn/admin/notifications/{evt_ids_a['approval.requested']}" in body

    # Verify bot.paused delivery for A2 is TELEGRAM_OUTCOME_UNKNOWN
    async with seed_sessions() as s:
        await s.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        rows = (
            await s.execute(
                select(OwnerNotificationDelivery).where(
                    OwnerNotificationDelivery.outbox_event_id == evt_ids_a["bot.paused"],
                    OwnerNotificationDelivery.membership_id == m_a2,
                )
            )
        ).scalars().all()
        assert len(rows) == 1
        assert rows[0].last_error_code == TELEGRAM_OUTCOME_UNKNOWN

        # Verify approval.cancelled (history-only) created 0 deliveries
        hist_deliv = (
            await s.execute(
                select(OwnerNotificationDelivery).where(
                    OwnerNotificationDelivery.outbox_event_id == evt_ids_a["approval.cancelled"]
                )
            )
        ).scalars().all()
        assert hist_deliv == []

    # Second pass retries ONLY A2's bot.paused
    sender.sent.clear()
    clock[0] = now1 + timedelta(minutes=5)
    await consumer.process_owner_deliveries_once(limit=20)
    assert [c for c, _ in sender.sent] == [chat_a2]
    assert str(evt_ids_a["bot.paused"]) in sender.sent[0][1]

    # 2. Late link: link Owner A3 AFTER snapshot -> A3 must NOT receive old events, only new bot.resumed
    async with seed_eng.begin() as conn:
        await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        await conn.execute(
            text(
                "INSERT INTO telegram_binding (id, workspace_id, membership_id, telegram_user_id, verified_at) "
                "VALUES (:id, :ws, :mid, :tuid, :now)"
            ),
            {"id": b_a3, "ws": ws_a, "mid": m_a3, "tuid": str(chat_a3), "now": now1 + timedelta(minutes=6)},
        )
        evt_resumed = uuid4()
        await conn.execute(
            text(
                "INSERT INTO outbox_event (id, workspace_id, event_type, aggregate_type, aggregate_id, occurred_at, correlation_id, idempotency_key, schema_version, payload, available_at, status, attempts) "
                "VALUES (:id, :ws, 'bot.resumed', 'bot_control', :aid, :occ, :cid, '485-a-resumed', 1, CAST(:pl AS jsonb), :occ, 'PENDING', 0)"
            ),
            {"id": evt_resumed, "ws": ws_a, "aid": uuid4(), "occ": now1 + timedelta(minutes=6), "cid": uuid4(), "pl": json.dumps({"action": "bot.resume"})},
        )
    sender.sent.clear()
    clock[0] = now1 + timedelta(minutes=7)
    await consumer.process_owner_deliveries_once(limit=20)
    assert sorted(c for c, _ in sender.sent) == [chat_a1, chat_a2, chat_a3]
    for _cid, body in sender.sent:
        assert str(evt_resumed) in body

    # 3. Revoke-before-send: A3 fails transiently on pass 1 -> revoke A3 -> pass 2 cancels without sending
    evt_disabled = uuid4()
    async with seed_eng.begin() as conn:
        await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        await conn.execute(
            text(
                "INSERT INTO outbox_event (id, workspace_id, event_type, aggregate_type, aggregate_id, occurred_at, correlation_id, idempotency_key, schema_version, payload, available_at, status, attempts) "
                "VALUES (:id, :ws, 'bot.disabled', 'bot_control', :aid, :occ, :cid, '485-a-disabled', 1, CAST(:pl AS jsonb), :occ, 'PENDING', 0)"
            ),
            {"id": evt_disabled, "ws": ws_a, "aid": uuid4(), "occ": now1 + timedelta(minutes=8), "cid": uuid4(), "pl": json.dumps({"action": "bot.disable"})},
        )
    sender.sent.clear()
    sender.fail_once_rules[chat_a3] = str(evt_disabled)
    clock[0] = now1 + timedelta(minutes=8)
    await consumer.process_owner_deliveries_once(limit=20)
    assert sorted(c for c, _ in sender.sent) == [chat_a1, chat_a2]

    async with seed_eng.begin() as conn:
        await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        await conn.execute(
            text("UPDATE telegram_binding SET revoked_at = :now WHERE id = :id"),
            {"id": b_a3, "now": now1 + timedelta(minutes=9)},
        )
    sender.sent.clear()
    clock[0] = now1 + timedelta(minutes=10)
    await consumer.process_owner_deliveries_once(limit=20)
    assert sender.sent == []
    async with seed_sessions() as s:
        await s.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        a3_deliv = (
            await s.execute(
                select(OwnerNotificationDelivery).where(
                    OwnerNotificationDelivery.outbox_event_id == evt_disabled,
                    OwnerNotificationDelivery.membership_id == m_a3,
                )
            )
        ).scalar_one()
        assert a3_deliv.state == "CANCELLED"
        assert a3_deliv.last_error_code == RECIPIENT_REVOKED_OR_INELIGIBLE

    # 4. Admin Web API + HTML isolation (crypidian_admin_web)
    id_a1 = _make_identity(u_a1, m_a1, ws_a, Role.OWNER, "a1@485.test")
    id_op = _make_identity(u_op, m_op, ws_a, Role.OPERATOR, "op@485.test")
    id_b = _make_identity(u_b, m_b, ws_b, Role.OWNER, "b@485.test")

    client_a1 = TestClient(_build_web_app(id_a1, web_sessions))
    client_op = TestClient(_build_web_app(id_op, web_sessions))
    client_b = TestClient(_build_web_app(id_b, web_sessions))

    res_a1 = client_a1.get("/api/v1/owner-notifications")
    assert res_a1.status_code == 200
    assert res_a1.headers["cache-control"] == "no-store"
    items_a1 = res_a1.json()["items"]
    assert any(i["event_id"] == str(evt_ids_a["approval.cancelled"]) and i["delivery_mode"] == "HISTORY_ONLY" for i in items_a1)
    assert str(chat_a1) not in res_a1.text

    res_a1_html = client_a1.get(f"/admin/notifications/{evt_ids_a['bot.paused']}")
    assert res_a1_html.status_code == 200
    assert str(chat_a1) not in res_a1_html.text

    # Non-owner Operator A -> 403
    assert client_op.get("/api/v1/owner-notifications").status_code == 403
    assert client_op.get("/admin/notifications").status_code == 403

    # Owner B -> 404 on Workspace A URLs + empty Workspace B list
    res_b_list = client_b.get("/api/v1/owner-notifications")
    assert res_b_list.status_code == 200
    assert res_b_list.json()["items"] == []

    res_b_api_404 = client_b.get(f"/api/v1/owner-notifications/{evt_ids_a['bot.paused']}")
    assert res_b_api_404.status_code == 404
    assert res_b_api_404.headers["cache-control"] == "no-store"

    res_b_html_404 = client_b.get(f"/admin/notifications/{evt_ids_a['bot.paused']}")
    assert res_b_html_404.status_code == 404
    assert res_b_html_404.headers["cache-control"] == "no-store"

    # 5. CRY-488: Producer enqueue_operational_alert chặn URL phishing & ghi đè envelope/secret
    phish_corr = uuid4()
    async with UnitOfWork(seed_sessions, workspace_id=ws_a, actor_membership_id=m_a1) as unit:
        enqueue_operational_alert(
            unit,
            event_type="settings.published",
            aggregate_type="workspace_settings",
            aggregate_id=uuid4(),
            occurred_at=now1 + timedelta(minutes=11),
            correlation_id=phish_corr,
            idempotency_key="488-e2e-phish",
            reason="Cập nhật https://evil.example/steal và www.evil.example/x",
            reason_code="SETTINGS_PUBLISH",
            extra_payload={
                "workspace_id": str(ws_b),
                "reason": "Ghi đè giả mạo",
                "bot_token": "123456:ABCDEFGHIJKLMNOPQRSTUVWX",
                "version": 9,
            },
        )
    sender.sent.clear()
    clock[0] = datetime.now(UTC) + timedelta(seconds=5)
    await consumer.process_owner_deliveries_once(limit=20)
    assert sorted(c for c, _ in sender.sent) == [chat_a1, chat_a2]
    for _cid, body in sender.sent:
        assert "evil.example" not in body
        assert "123456:ABCDEFGHIJKLMNOPQRSTUVWX" not in body
        assert "[ĐÃ ẨN URL]" in body
        assert "https://admin.crypidian.vn/admin/notifications/" in body
    async with seed_sessions() as s:
        await s.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        phish_ev = (
            await s.execute(select(OutboxEvent).where(OutboxEvent.idempotency_key == "488-e2e-phish"))
        ).scalar_one()
        assert phish_ev.workspace_id == ws_a
        assert phish_ev.payload["workspace_id"] == str(ws_a)
        assert phish_ev.payload["version"] == 9
        assert "bot_token" not in phish_ev.payload
        assert "evil.example" not in phish_ev.payload["reason"]
        assert "Ghi đè giả mạo" not in phish_ev.payload["reason"]

    await seed_eng.dispose()
    await worker_eng.dispose()
    await web_eng.dispose()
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
        heads_res = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "-T",
                *vol_args,
                "migrator",
                "alembic",
                "heads",
            ],
            env=env,
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        )
        assert heads_res.stdout.strip() == "r1a2b3c4d5e6 (head)", heads_res.stdout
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
