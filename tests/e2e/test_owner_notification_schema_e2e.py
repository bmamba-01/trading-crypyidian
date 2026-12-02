# ruff: noqa: E501
"""PostgreSQL Compose E2E cho WP-04F Task 1 (CRY-479): Schema, RLS, ACL và Downgrade Guard.

Chứng minh trên PostgreSQL thật:
1. Upgrade từ `i2c3d4e5f6a7` (đã có sẵn CRY-274 history: `outbox_event` + `consumer_receipt`)
   lên sole head `j3d4e5f6a7b8`, chạy `alembic check` và xác minh history cũ giữ nguyên 100%.
2. Xác minh ràng buộc dữ liệu:
   - Ghi được manifest rỗng (`recipient_count = 0`) và manifest có người nhận.
   - Chặn duplicate manifest theo `(workspace_id, outbox_event_id)` và duplicate delivery theo
     `(workspace_id, outbox_event_id, telegram_binding_id)`.
   - Chặn composite FK cross-workspace (binding của workspace B không thể gắn vào event workspace A).
   - Chặn CHECK sai trạng thái / thiếu `completed_at` khi `SENT` / thiếu `lease_owner` khi `PROCESSING`.
3. Xác minh FORCE RLS và effective grants theo role thật:
   - `crypidian_signal_worker`: INSERT/SELECT manifest (bị chặn UPDATE/DELETE), INSERT/SELECT và
     UPDATE đúng 7 cột trên delivery (bị chặn UPDATE `workspace_id`/`telegram_binding_id` và DELETE),
     RLS cách ly hoàn toàn workspace A ↔ B.
   - `crypidian_admin_web`: chỉ SELECT trong phạm vi workspace (bị chặn INSERT/UPDATE/DELETE).
   - `crypidian_app` / `PUBLIC`: không có quyền ghi/xóa trên cả hai bảng.
4. Xác minh downgrade fail-closed:
   - Khi còn manifest/delivery evidence → `alembic downgrade i2c3d4e5f6a7` thất bại với
     `WP04F_DOWNGRADE_BLOCKED_EVIDENCE_PRESENT`, không xóa thầm dữ liệu.
   - Khi dọn sạch dữ liệu bảng WP-04F → `alembic downgrade i2c3d4e5f6a7` và `upgrade head` đạt sạch.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from scripts.docker_image import build_image_reference, ensure_image_available


def test_owner_notification_schema_rls_grants_and_fail_closed_downgrade_e2e() -> None:
    """Compose PostgreSQL E2E đầy đủ cho CRY-479 (upgrade, RLS, ACL, constraints, downgrade)."""
    repo_root = Path(__file__).resolve().parents[2]
    compose_file = repo_root / "compose.yaml"
    project_name = f"crypidian-cry479-notif-{uuid4().hex[:10]}"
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

    seed_pre_upgrade = """
import asyncio
from datetime import UTC, datetime
from uuid import UUID, uuid4
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

WS_A = UUID("11111111-1111-4111-8111-111111111111")
WS_B = UUID("22222222-2222-4222-8222-222222222222")
EVT_A1 = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1")
EVT_A2 = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2")
EVT_B1 = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb1")
USER_A = UUID("33333333-3333-4333-8333-333333333331")
USER_B = UUID("33333333-3333-4333-8333-333333333332")
MEM_A = UUID("44444444-4444-4444-8444-444444444441")
MEM_B = UUID("44444444-4444-4444-8444-444444444442")
BIND_A = UUID("55555555-5555-4555-8555-555555555551")
BIND_B = UUID("55555555-5555-4555-8555-555555555552")

async def main() -> None:
    pw = open("/run/secrets/postgres_password", encoding="utf-8").read().strip()
    eng = create_async_engine(f"postgresql+psycopg://crypidian_admin:{pw}@postgres:5432/crypidian")
    now = datetime.now(UTC)
    async with eng.begin() as conn:
        for ws, slug, uid, email, mid, bid, tg_uid, evt_id in (
            (WS_A, "ws-a-479", USER_A, "a479@test.local", MEM_A, BIND_A, "100001", EVT_A1),
            (WS_B, "ws-b-479", USER_B, "b479@test.local", MEM_B, BIND_B, "100002", EVT_B1),
        ):
            await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws)})
            await conn.execute(
                text("INSERT INTO workspace (id, slug, name, mode, status) VALUES (:id, :slug, :slug, 'PAPER', 'ACTIVE')"),
                {"id": ws, "slug": slug},
            )
            await conn.execute(
                text("INSERT INTO user_account (id, email_normalized, password_hash, status) VALUES (:id, :em, 'h', 'ACTIVE')"),
                {"id": uid, "em": email},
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
                text(
                    "INSERT INTO telegram_binding (id, workspace_id, membership_id, telegram_user_id, verified_at) "
                    "VALUES (:id, :ws, :mid, :tuid, :now)"
                ),
                {"id": bid, "ws": ws, "mid": mid, "tuid": tg_uid, "now": now},
            )
            await conn.execute(
                text(
                    "INSERT INTO outbox_event (id, workspace_id, event_type, aggregate_type, aggregate_id, occurred_at, "
                    "correlation_id, idempotency_key, schema_version, payload, status, attempts) "
                    "VALUES (:id, :ws, 'ops.breaker.tripped.v1', 'bot', :agg, :now, :corr, :ik, 1, '{}'::jsonb, 'DELIVERED', 1)"
                ),
                {"id": evt_id, "ws": ws, "agg": uuid4(), "now": now, "corr": uuid4(), "ik": f"ik-{evt_id}"},
            )
            await conn.execute(
                text(
                    "INSERT INTO consumer_receipt (id, workspace_id, outbox_event_id, consumer_name, processed_at) "
                    "VALUES (:id, :ws, :eid, 'ops.telegram_alert.v1', :now)"
                ),
                {"id": uuid4(), "ws": ws, "eid": evt_id, "now": now},
            )
        # Thêm EVT_A2 cho manifest rỗng
        await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(WS_A)})
        await conn.execute(
            text(
                "INSERT INTO outbox_event (id, workspace_id, event_type, aggregate_type, aggregate_id, occurred_at, "
                "correlation_id, idempotency_key, schema_version, payload, status, attempts) "
                "VALUES (:id, :ws, 'ops.breaker.tripped.v1', 'bot', :agg, :now, :corr, 'ik-empty-a2', 1, '{}'::jsonb, 'PENDING', 0)"
            ),
            {"id": EVT_A2, "ws": WS_A, "agg": uuid4(), "now": now, "corr": uuid4()},
        )
    await eng.dispose()
    print("SEEDED_OK")

asyncio.run(main())
"""

    verify_post_upgrade = """
import asyncio
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import create_async_engine

WS_A = UUID("11111111-1111-4111-8111-111111111111")
WS_B = UUID("22222222-2222-4222-8222-222222222222")
EVT_A1 = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1")
EVT_A2 = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2")
EVT_B1 = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb1")
MEM_A = UUID("44444444-4444-4444-8444-444444444441")
BIND_A = UUID("55555555-5555-4555-8555-555555555551")
BIND_B = UUID("55555555-5555-4555-8555-555555555552")

async def main() -> None:
    admin_pw = open("/run/secrets/postgres_password", encoding="utf-8").read().strip()
    worker_pw = open("/run/secrets/database_signal_worker_password", encoding="utf-8").read().strip()
    web_pw = open("/run/secrets/database_admin_web_password", encoding="utf-8").read().strip()

    admin_eng = create_async_engine(f"postgresql+psycopg://crypidian_admin:{admin_pw}@postgres:5432/crypidian")
    worker_eng = create_async_engine(f"postgresql+psycopg://crypidian_signal_worker:{worker_pw}@postgres:5432/crypidian")
    web_eng = create_async_engine(f"postgresql+psycopg://crypidian_admin_web:{web_pw}@postgres:5432/crypidian")

    now = datetime.now(UTC)
    man_a1, man_a2, deliv_a1 = uuid4(), uuid4(), uuid4()

    # 1. Xác minh history CRY-274 cũ vẫn còn nguyên vẹn
    async with admin_eng.connect() as conn:
        cnt_outbox = await conn.scalar(text("SELECT count(*) FROM outbox_event"))
        cnt_receipt = await conn.scalar(text("SELECT count(*) FROM consumer_receipt"))
        assert cnt_outbox == 3, cnt_outbox
        assert cnt_receipt == 2, cnt_receipt

        # Xác minh effective grants: public & crypidian_app không có quyền ghi/xóa
        for tbl in ("owner_notification_recipient_manifest", "owner_notification_delivery"):
            for role in ("public", "crypidian_app"):
                for priv in ("INSERT", "UPDATE", "DELETE"):
                    has_p = await conn.scalar(
                        text("SELECT pg_catalog.has_table_privilege(:r, :t, :p)"),
                        {"r": role, "t": f"public.{tbl}", "p": priv},
                    )
                    assert has_p is False, f"{role} unexpectedly has {priv} on {tbl}"
            # FORCE RLS bật
            rel = await conn.execute(
                text("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t"),
                {"t": tbl},
            )
            rls_row = rel.one()
            assert rls_row[0] is True and rls_row[1] is True, rls_row

    # 2. Signal worker: ghi manifest non-empty, manifest rỗng (recipient_count=0), và delivery
    async with worker_eng.begin() as conn:
        await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(WS_A)})
        await conn.execute(
            text(
                "INSERT INTO owner_notification_recipient_manifest (id, workspace_id, outbox_event_id, resolved_at, recipient_count) "
                "VALUES (:id, :ws, :eid, :now, 1)"
            ),
            {"id": man_a1, "ws": WS_A, "eid": EVT_A1, "now": now},
        )
        await conn.execute(
            text(
                "INSERT INTO owner_notification_recipient_manifest (id, workspace_id, outbox_event_id, resolved_at, recipient_count) "
                "VALUES (:id, :ws, :eid, :now, 0)"
            ),
            {"id": man_a2, "ws": WS_A, "eid": EVT_A2, "now": now},
        )
        await conn.execute(
            text(
                "INSERT INTO owner_notification_delivery "
                "(id, workspace_id, manifest_id, outbox_event_id, telegram_binding_id, membership_id, state, attempts) "
                "VALUES (:id, :ws, :mid, :eid, :bid, :mem, 'PENDING', 0)"
            ),
            {"id": deliv_a1, "ws": WS_A, "mid": man_a1, "eid": EVT_A1, "bid": BIND_A, "mem": MEM_A},
        )
        # Claim/Update hợp lệ trên đúng 7 cột được cấp
        await conn.execute(
            text(
                "UPDATE owner_notification_delivery "
                "SET state='PROCESSING', attempts=1, lease_owner='w1', lease_expires_at=:exp "
                "WHERE id=:id"
            ),
            {"id": deliv_a1, "exp": now + timedelta(seconds=60)},
        )
        await conn.execute(
            text(
                "UPDATE owner_notification_delivery "
                "SET state='SENT', lease_owner=NULL, lease_expires_at=NULL, completed_at=:now "
                "WHERE id=:id"
            ),
            {"id": deliv_a1, "now": now},
        )

    # 3. Kiểm tra các ca bị từ chối: duplicate, cross-workspace FK, CHECK, UPDATE/DELETE trái quyền
    async def expect_error(eng, ws, sql, params, exc_types):
        try:
            async with eng.begin() as conn:
                await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws)})
                await conn.execute(text(sql), params)
        except exc_types:
            return
        raise AssertionError(f"Expected {exc_types} for: {sql}")

    # Duplicate manifest
    await expect_error(
        worker_eng, WS_A,
        "INSERT INTO owner_notification_recipient_manifest (id, workspace_id, outbox_event_id, resolved_at, recipient_count) VALUES (:id, :ws, :eid, :now, 0)",
        {"id": uuid4(), "ws": WS_A, "eid": EVT_A1, "now": now},
        (IntegrityError,),
    )
    # Duplicate delivery
    await expect_error(
        worker_eng, WS_A,
        "INSERT INTO owner_notification_delivery (id, workspace_id, manifest_id, outbox_event_id, telegram_binding_id, membership_id, state, attempts) VALUES (:id, :ws, :mid, :eid, :bid, :mem, 'PENDING', 0)",
        {"id": uuid4(), "ws": WS_A, "mid": man_a1, "eid": EVT_A1, "bid": BIND_A, "mem": MEM_A},
        (IntegrityError,),
    )
    # Cross-workspace FK (binding của WS_B gắn vào event của WS_A)
    await expect_error(
        worker_eng, WS_A,
        "INSERT INTO owner_notification_delivery (id, workspace_id, manifest_id, outbox_event_id, telegram_binding_id, membership_id, state, attempts) VALUES (:id, :ws, :mid, :eid, :bid, :mem, 'PENDING', 0)",
        {"id": uuid4(), "ws": WS_A, "mid": man_a1, "eid": EVT_A1, "bid": BIND_B, "mem": MEM_A},
        (IntegrityError,),
    )
    # Worker bị chặn UPDATE manifest, UPDATE cột cấm trên delivery, và DELETE
    await expect_error(
        worker_eng, WS_A,
        "UPDATE owner_notification_recipient_manifest SET recipient_count = 9 WHERE id = :id",
        {"id": man_a1},
        (ProgrammingError,),
    )
    await expect_error(
        worker_eng, WS_A,
        "UPDATE owner_notification_delivery SET telegram_binding_id = :bid WHERE id = :id",
        {"id": deliv_a1, "bid": BIND_A},
        (ProgrammingError,),
    )
    await expect_error(
        worker_eng, WS_A,
        "DELETE FROM owner_notification_delivery WHERE id = :id",
        {"id": deliv_a1},
        (ProgrammingError,),
    )

    # 4. Admin web: bị thu hồi SELECT manifest ở n7b8c9d0e1f2; delivery chỉ đọc được với app.membership_id của Owner
    await expect_error(
        web_eng,
        WS_A,
        "SELECT count(*) FROM owner_notification_recipient_manifest",
        {},
        (ProgrammingError,),
    )
    await expect_error(
        web_eng,
        WS_A,
        "SELECT count(*) FROM owner_notification_delivery",
        {},
        (ProgrammingError,),
    )
    async with web_eng.connect() as conn:
        await conn.execute(
            text(
                "SELECT set_config('app.workspace_id', :ws, true), "
                "set_config('app.membership_id', :mem, true)"
            ),
            {"ws": str(WS_A), "mem": str(MEM_A)},
        )
        proj_rows = (
            await conn.execute(
                text(
                    "SELECT outbox_event_id, delivery_status "
                    "FROM public.wp04f_project_owner_deliveries(:ws, :mem, NULL)"
                ),
                {"ws": WS_A, "mem": MEM_A},
            )
        ).all()
        assert len(proj_rows) == 1
        cross_rows = (
            await conn.execute(
                text(
                    "SELECT outbox_event_id FROM public.wp04f_project_owner_deliveries(:ws, :mem, NULL)"
                ),
                {"ws": WS_B, "mem": MEM_A},
            )
        ).all()
        assert cross_rows == []

    await expect_error(
        web_eng, WS_A,
        "INSERT INTO owner_notification_recipient_manifest (id, workspace_id, outbox_event_id, resolved_at, recipient_count) VALUES (:id, :ws, :eid, :now, 0)",
        {"id": uuid4(), "ws": WS_A, "eid": EVT_B1, "now": now},
        (ProgrammingError,),
    )

    await admin_eng.dispose()
    await worker_eng.dispose()
    await web_eng.dispose()
    print(json.dumps({"ok": True}))

asyncio.run(main())
"""

    cleanup_wp04f_rows = """
import asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

async def main() -> None:
    pw = open("/run/secrets/postgres_password", encoding="utf-8").read().strip()
    eng = create_async_engine(f"postgresql+psycopg://crypidian_admin:{pw}@postgres:5432/crypidian")
    async with eng.begin() as conn:
        await conn.execute(text("DELETE FROM owner_notification_delivery"))
        await conn.execute(text("DELETE FROM owner_notification_recipient_manifest"))
    await eng.dispose()

asyncio.run(main())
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
        # 1. Nâng lên revision trước WP-04F và seed CRY-274 history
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
                "i2c3d4e5f6a7",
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
                "python",
                "-c",
                seed_pre_upgrade,
            ],
            env=env,
            cwd=repo_root,
            check=True,
        )
        # 2. Upgrade lên head j3d4e5f6a7b8 + kiểm tra alembic check & heads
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
        heads = subprocess.run(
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
        assert "q0e1f2a3b4c5 (head)" in heads.stdout, heads.stdout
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
        # 3. Xác minh RLS, ACL, constraints và giữ nguyên CRY-274 history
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
                verify_post_upgrade,
            ],
            env=env,
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
        assert res.returncode == 0, res.stdout + "\n" + res.stderr
        assert '"ok": true' in res.stdout, res.stdout

        # 4a. Downgrade fail-closed khi còn evidence (KHÔNG được thành công)
        blocked_down = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "-T",
                "-e",
                "TRADING_BOT_DATABASE_USER=crypidian_admin",
                "-e",
                "TRADING_BOT_DATABASE_PASSWORD_FILE=/run/secrets/postgres_password",
                *vol_args,
                "migrator",
                "alembic",
                "downgrade",
                "i2c3d4e5f6a7",
            ],
            env=env,
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
        assert blocked_down.returncode != 0
        assert "WP04F_DOWNGRADE_BLOCKED_EVIDENCE_PRESENT" in (
            blocked_down.stdout + blocked_down.stderr
        )

        # 4b. Dọn bảng WP-04F rỗng -> downgrade thành công -> upgrade head trở lại
        subprocess.run(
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
                cleanup_wp04f_rows,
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
                "downgrade",
                "i2c3d4e5f6a7",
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
            [*base_cmd, "down", "-v", "--remove-orphans"],
            env=env,
            cwd=repo_root,
            check=False,
        )
