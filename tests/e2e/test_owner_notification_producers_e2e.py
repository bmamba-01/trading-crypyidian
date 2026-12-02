"""CRY-481 E2E: Producer runtime/settings/risk/strategy trên PostgreSQL Compose thật."""
# ruff: noqa: E501

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

from scripts.docker_image import build_image_reference, ensure_image_available


def test_owner_notification_producers_atomic_and_signal_worker_rls_e2e() -> None:
    repo_root = Path(__file__).parents[2]
    subprocess.run(
        [sys.executable, "scripts/prepare_local_secrets.py"],
        check=True,
        cwd=repo_root,
        capture_output=True,
    )
    project = f"crypidian-cry481-prod-{uuid.uuid4().hex[:10]}"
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
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from trading_bot.adapters.database.models import (
    OutboxEvent,
    OwnerNotificationDelivery,
    OwnerNotificationRecipientManifest,
)
from trading_bot.admin.risk_appetite_service import RiskAppetiteService, RiskAppetiteUpdate
from trading_bot.admin.settings_service import SettingsAdminService
from trading_bot.admin.strategy_release_service import StrategyReleaseAdminService
from trading_bot.application.operational_alert_outbox import (
    OPERATIONAL_ALERT_EVENT_TYPES,
    OperationalAlertOutboxConsumer,
    enqueue_operational_alert,
)
from trading_bot.application.outbox import UnitOfWork
from trading_bot.auth.policy import Principal, Role
from trading_bot.config.workspace_settings import WorkspaceSettings


class _FakeSender:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.sent: list[tuple[int, str, int | None]] = []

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
        self.sent.append((chat_id, text_body, message_thread_id))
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
    admin_sessions = async_sessionmaker(web_engine, expire_on_commit=False)
    seed_sessions = async_sessionmaker(seed_engine, expire_on_commit=False)
    worker_sessions = async_sessionmaker(worker_engine, expire_on_commit=False)

    now = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)
    ws_a, ws_b = uuid4(), uuid4()
    u_a, u_b = uuid4(), uuid4()
    m_a, m_b = uuid4(), uuid4()
    b_a, b_b = uuid4(), uuid4()
    rp_a, rp_b = uuid4(), uuid4()

    rp_settings = {
        "schema_version": 1,
        "hard_caps": {
            "max_positions": 3,
            "max_aggregate_open_risk": "0.10",
            "max_notional": "10000",
            "max_leverage": "5",
            "max_symbol_notional": "5000",
            "max_concentration_fraction": "0.50",
            "max_daily_loss": "0.05",
            "max_rolling_loss": "0.08",
            "max_account_age_seconds": 120,
            "max_data_age_seconds": 60,
        },
    }
    async with seed_engine.begin() as conn:
        for ws, slug, uid, mid, bid, tg_uid, rp_id in (
            (ws_a, "ws-481-a", u_a, m_a, b_a, "81001", rp_a),
            (ws_b, "ws-481-b", u_b, m_b, b_b, "81002", rp_b),
        ):
            await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws)})
            await conn.execute(
                text("INSERT INTO workspace (id, slug, name, mode, status) VALUES (:id, :slug, :slug, 'PAPER', 'ACTIVE')"),
                {"id": ws, "slug": slug},
            )
            await conn.execute(
                text("INSERT INTO user_account (id, email_normalized, password_hash, status) VALUES (:id, :em, 'h', 'ACTIVE')"),
                {"id": uid, "em": f"{slug}@test.local"},
            )
            await conn.execute(
                text("INSERT INTO user_membership (id, workspace_id, user_id, status) VALUES (:id, :ws, :uid, 'ACTIVE')"),
                {"id": mid, "ws": ws, "uid": uid},
            )
            await conn.execute(
                text("INSERT INTO role_binding (id, workspace_id, membership_id, role) VALUES (:id, :ws, :mid, 'owner')"),
                {"id": uuid4(), "ws": ws, "mid": mid},
            )
            await conn.execute(
                text("INSERT INTO telegram_binding (id, workspace_id, membership_id, telegram_user_id, verified_at) VALUES (:id, :ws, :mid, :tg, :now)"),
                {"id": bid, "ws": ws, "mid": mid, "tg": tg_uid, "now": now},
            )
            await conn.execute(
                text(
                    "INSERT INTO risk_profile_version (id, workspace_id, name, version, max_risk_fraction, max_open_risk_fraction, settings, is_active) "
                    "VALUES (:id, :ws, 'default', 1, 0.01, 0.10, CAST(:settings AS jsonb), true)"
                ),
                {"id": rp_id, "ws": ws, "settings": json.dumps(rp_settings)},
            )

    principal_a = Principal(
        user_id=u_a,
        membership_id=m_a,
        workspace_id=ws_a,
        roles=frozenset({Role.OWNER}),
        mfa_verified_at=datetime.now(UTC),
    )

    # 1. SettingsAdminService: draft -> 0 event; publish -> 1 settings.published; rollback -> 1 settings.rolled_back
    settings_svc = SettingsAdminService(admin_sessions)
    base_settings = WorkspaceSettings.model_validate(
        {
            "schema_version": 1,
            "runtime": {"mode": "PAPER", "timezone": "UTC"},
            "market_data": {
                "venue": "BINANCE_USDM",
                "symbols": ["BTCUSDT"],
                "timeframes": ["5m", "1h"],
                "max_age_seconds": 30,
            },
            "features": {"formula_version": "features-v1", "sessions_timezone": "UTC"},
            "strategy": {
                "default_release": "h01-v1",
                "parameters": {},
                "entry_timeframe": "5m",
                "confirmation_timeframe": "1h",
            },
            "risk": {
                "profile_version_id": str(rp_a),
                "workspace_max_open_risk_fraction": "0.10",
                "max_drawdown_fraction": "0.10",
            },
            "paper_execution": {
                "quote_asset": "USDT",
                "starting_equity": "10000",
                "fee_schedule_version": "fees-v1",
                "fill_model": "next_bar_with_adverse_costs",
            },
        }
    )
    d1 = await settings_svc.create_draft(
        principal_a, settings=base_settings, expected_parent_version_id=None
    )
    async with seed_sessions() as sess:
        await sess.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        alert_events = (
            await sess.scalars(
                select(OutboxEvent).where(OutboxEvent.event_type.in_(OPERATIONAL_ALERT_EVENT_TYPES))
            )
        ).all()
        assert len(alert_events) == 0

    p1 = await settings_svc.publish_draft(
        principal_a,
        draft_id=UUID(str(d1["id"])),
        expected_revision=1,
        reason="Công bố cấu hình đầu tiên api_key=HIDE_ME_481; xem https://evil.example/leak",
    )
    assert p1["status"] == "PUBLISHED"

    # Tạo bản 2 và rollback về bản 1
    s2 = WorkspaceSettings.model_validate(
        base_settings.model_dump(mode="json")
        | {
            "market_data": {
                "venue": "BINANCE_USDM",
                "symbols": ["BTCUSDT", "ETHUSDT"],
                "timeframes": ["5m", "1h"],
                "max_age_seconds": 30,
            }
        }
    )
    d2 = await settings_svc.create_draft(
        principal_a,
        settings=s2,
        expected_parent_version_id=UUID(str(p1["id"])),
    )
    await settings_svc.publish_draft(
        principal_a,
        draft_id=UUID(str(d2["id"])),
        expected_revision=1,
        reason="Thêm ETHUSDT",
    )
    await settings_svc.rollback(principal_a, version=1, reason="Quay lại bản 1")

    # 2. RiskAppetiteService: unchanged -> 0 event; change -> 1 risk_appetite.published
    risk_svc = RiskAppetiteService(admin_sessions, settings_svc)
    base_caps = {
        "max_aggregate_open_risk": Decimal("0.10"),
        "max_notional": Decimal("10000"),
        "max_leverage": Decimal("5"),
        "max_symbol_notional": Decimal("5000"),
        "max_concentration_fraction": Decimal("0.50"),
        "max_daily_loss": Decimal("0.05"),
        "max_rolling_loss": Decimal("0.08"),
    }
    changed = await risk_svc.save(
        principal_a,
        RiskAppetiteUpdate(
            per_trade_risk_fraction=Decimal("0.01"),
            account_max_open_risk_fraction=Decimal("0.08"),
            max_positions=3,
            caps=base_caps,
            workspace_max_open_risk_fraction=Decimal("0.08"),
            max_drawdown_fraction=Decimal("0.10"),
            reason="Giảm khẩu vị rủi ro xuống 8%",
        ),
    )
    assert changed["status"] == "published", changed

    unchanged = await risk_svc.save(
        principal_a,
        RiskAppetiteUpdate(
            per_trade_risk_fraction=Decimal("0.01"),
            account_max_open_risk_fraction=Decimal("0.08"),
            max_positions=3,
            caps=base_caps,
            workspace_max_open_risk_fraction=Decimal("0.08"),
            max_drawdown_fraction=Decimal("0.10"),
            reason="Lưu lặp không đổi",
        ),
    )
    assert unchanged["status"] == "unchanged", unchanged
    assert changed["status"] == "published"

    # 3. StrategyReleaseAdminService: publish -> 1 event; publish lặp noop -> 0 thêm; retire -> 1 event
    sr_svc = StrategyReleaseAdminService(admin_sessions)
    await sr_svc.publish_release(principal_a, release_id="h01-v1", reason="Mở release H01")
    await sr_svc.publish_release(principal_a, release_id="h01-v1", reason="Lặp lại noop")
    await sr_svc.retire_release(principal_a, release_id="h01-v1", reason="Thu hồi H01")

    async with seed_sessions() as sess:
        await sess.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        events = (await sess.scalars(select(OutboxEvent).order_by(OutboxEvent.created_at))).all()
        types = [e.event_type for e in events]
        assert types.count("settings.published") == 3  # 2 từ settings_svc + 1 từ risk_svc publish_draft
        assert types.count("settings.rolled_back") == 1
        assert types.count("risk_appetite.published") == 1
        assert types.count("strategy_release.published") == 1  # noop không tạo thêm
        assert types.count("strategy_release.retired") == 1
        first_publish = next(
            event
            for event in events
            if event.event_type == "settings.published"
            and event.payload.get("reason", "").startswith("Công bố cấu hình đầu tiên")
        )
        assert "evil.example" not in first_publish.payload["reason"]
        assert "[LIÊN KẾT ĐÃ ẨN]" in first_publish.payload["reason"]

    # Approval cancelled/expired chỉ vào history; consumer không được claim để gửi Telegram.
    history_only_ids = [uuid4(), uuid4()]
    approval_push_id = uuid4()
    async with UnitOfWork(seed_sessions, workspace_id=ws_a) as unit:
        for event_id, event_type in zip(
            history_only_ids, ("approval.cancelled", "approval.expired"), strict=True
        ):
            enqueue_operational_alert(
                unit,
                event_type=event_type,
                aggregate_type="approval_request",
                aggregate_id=event_id,
                occurred_at=now,
                correlation_id=uuid4(),
                idempotency_key=f"owner-approval-history:{event_id}",
                reason="Chỉ lưu lịch sử",
                extra_payload={"approval_id": str(event_id), "status": event_type},
            )
        enqueue_operational_alert(
            unit,
            event_type="approval.requested",
            aggregate_type="approval_request",
            aggregate_id=approval_push_id,
            occurred_at=now,
            correlation_id=uuid4(),
            idempotency_key=f"owner-approval-push:{approval_push_id}",
            reason="Owner cần kiểm tra thay đổi được đề xuất",
            extra_payload={
                "approval_id": str(approval_push_id),
                "action": "settings.publish",
                "status": "PENDING",
                "subject_type": "workspace_settings_version",
            },
        )

    # 4. Consumer chạy bằng role DB thật crypidian_signal_worker (kiểm tra RLS approval allowlist)
    failing_consumer = OperationalAlertOutboxConsumer(
        worker_sessions,
        sender=_FakeSender(fail=True),
        workspace_id=ws_a,
        max_attempts=3,
        base_delay_seconds=0,
    )
    fail_summary = await failing_consumer.process_owner_deliveries_once(limit=50)
    assert fail_summary.retried >= 8 and fail_summary.sent == 0, fail_summary

    # Xác nhận lỗi Telegram không rollback settings/strategy release đã commit
    async with seed_sessions() as sess:
        await sess.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        assert await sess.scalar(text("SELECT count(*) FROM workspace_settings_version WHERE status='PUBLISHED'")) >= 4

    ok_sender = _FakeSender(fail=False)
    ok_consumer = OperationalAlertOutboxConsumer(
        worker_sessions,
        sender=ok_sender,
        workspace_id=ws_a,
        admin_base_url="https://admin.local",
        admin_allowed_hosts=("admin.local",),
        max_attempts=3,
        base_delay_seconds=0,
    )
    ok_summary = await ok_consumer.process_owner_deliveries_once(limit=50)
    assert ok_summary.sent == 8, ok_summary
    # Chỉ gửi tới Owner A (81001), tuyệt đối không gửi Workspace B (81002)
    assert all(cid == 81001 for cid, _, _ in ok_sender.sent)
    joined = "\n".join(body for _, body, _ in ok_sender.sent)
    assert "HIDE_ME_481" not in joined and "[ĐÃ ẨN BÍ MẬT]" in joined
    assert "evil.example" not in joined
    assert "Mã sự kiện:" in joined
    assert "Yêu cầu phê duyệt mới" in joined
    assert "https://admin.local/admin/notifications/" in joined
    async with seed_sessions() as sess:
        await sess.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        history_rows = (
            await sess.scalars(
                select(OutboxEvent).where(OutboxEvent.aggregate_id.in_(history_only_ids))
            )
        ).all()
        assert len(history_rows) == 2
        assert all(event.status == "PENDING" for event in history_rows)
        history_event_ids = [event.id for event in history_rows]
        deliveries = (
            await sess.scalars(
                select(OwnerNotificationDelivery).where(
                    OwnerNotificationDelivery.workspace_id == ws_a,
                    OwnerNotificationDelivery.outbox_event_id.in_(history_event_ids),
                )
            )
        ).all()
        manifests = (
            await sess.scalars(
                select(OwnerNotificationRecipientManifest).where(
                    OwnerNotificationRecipientManifest.workspace_id == ws_a,
                    OwnerNotificationRecipientManifest.outbox_event_id.in_(history_event_ids),
                )
            )
        ).all()
        assert deliveries == [] and manifests == []
        pushed_approval = (
            await sess.scalars(
                select(OutboxEvent).where(OutboxEvent.aggregate_id == approval_push_id)
            )
        ).one()
        assert pushed_approval.event_type == "approval.requested"
        assert pushed_approval.status == "DELIVERED"
        push_delivery = (
            await sess.scalars(
                select(OwnerNotificationDelivery).where(
                    OwnerNotificationDelivery.workspace_id == ws_a,
                    OwnerNotificationDelivery.outbox_event_id == pushed_approval.id,
                )
            )
        ).one()
        assert push_delivery.state == "SENT"

    await seed_engine.dispose()
    await web_engine.dispose()
    await worker_engine.dispose()
    print(json.dumps({"ok": True, "sent": len(ok_sender.sent)}))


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
        assert payload["sent"] == 8
    finally:
        subprocess.run(
            [*base_cmd, "down", "--volumes", "--remove-orphans"],
            env=env,
            cwd=repo_root,
            check=False,
            capture_output=True,
        )
