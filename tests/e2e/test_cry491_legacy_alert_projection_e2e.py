# ruff: noqa: E501
"""PostgreSQL Compose E2E cho CRY-491 (WP-04F/Review4): Projection legacy CRY-274 từ delivery ledger."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from scripts.docker_image import build_image_reference, ensure_image_available


def test_legacy_alert_delivery_projection_and_migration_e2e() -> None:
    """Compose PostgreSQL E2E chứng minh projection attempts/lỗi, mixed errors, legacy fallback, RLS và downgrade."""
    repo_root = Path(__file__).resolve().parents[2]
    compose_file = repo_root / "compose.yaml"
    project_name = f"crypidian-cry491-e2e-{uuid4().hex[:10]}"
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
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from trading_bot.application.operational_alert_outbox import list_operational_alerts
from trading_bot.application.outbox import UnitOfWork


async def run_drill() -> None:
    admin_pw = open("/run/secrets/postgres_password", encoding="utf-8").read().strip()
    web_pw = open("/run/secrets/database_admin_web_password", encoding="utf-8").read().strip()

    seed_eng = create_async_engine(f"postgresql+psycopg://crypidian_admin:{admin_pw}@postgres:5432/crypidian")
    web_eng = create_async_engine(f"postgresql+psycopg://crypidian_admin_web:{web_pw}@postgres:5432/crypidian")
    web_sessions = async_sessionmaker(web_eng, expire_on_commit=False)

    ws_a, ws_b = uuid4(), uuid4()
    u_a1, u_a2, u_b1 = uuid4(), uuid4(), uuid4()
    m_a1, m_a2, m_b1 = uuid4(), uuid4(), uuid4()
    b_a1, b_a2 = uuid4(), uuid4()
    ev_single, ev_mixed, ev_legacy, ev_b = uuid4(), uuid4(), uuid4(), uuid4()
    man_single, man_mixed = uuid4(), uuid4()
    t0 = datetime(2026, 12, 2, 7, 30, tzinfo=UTC)

    async with seed_eng.begin() as conn:
        for ws, slug in ((ws_a, "ws-491-a"), (ws_b, "ws-491-b")):
            await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws)})
            await conn.execute(
                text("INSERT INTO workspace (id, slug, name, mode, status) VALUES (:id, :slug, :slug, 'PAPER', 'ACTIVE')"),
                {"id": ws, "slug": slug},
            )
        for uid, em in ((u_a1, "a1@491.test"), (u_a2, "a2@491.test"), (u_b1, "b1@491.test")):
            await conn.execute(
                text("INSERT INTO user_account (id, email_normalized, password_hash, status) VALUES (:id, :em, 'h', 'ACTIVE')"),
                {"id": uid, "em": em},
            )
        for mid, ws, uid in ((m_a1, ws_a, u_a1), (m_a2, ws_a, u_a2), (m_b1, ws_b, u_b1)):
            await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws)})
            await conn.execute(
                text("INSERT INTO user_membership (id, workspace_id, user_id, status) VALUES (:id, :ws, :uid, 'ACTIVE')"),
                {"id": mid, "ws": ws, "uid": uid},
            )
            await conn.execute(
                text("INSERT INTO role_binding (id, workspace_id, membership_id, role) VALUES (:id, :ws, :mid, 'owner')"),
                {"id": uuid4(), "ws": ws, "mid": mid},
            )
        for bid, mid, tuid in ((b_a1, m_a1, "9101"), (b_a2, m_a2, "9102")):
            await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
            await conn.execute(
                text("INSERT INTO telegram_binding (id, workspace_id, membership_id, telegram_user_id, verified_at) VALUES (:id, :ws, :mid, :tuid, :now)"),
                {"id": bid, "ws": ws_a, "mid": mid, "tuid": tuid, "now": t0},
            )

        await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        for eid, ik, att, err in (
            (ev_single, "491-single", 0, None),
            (ev_mixed, "491-mixed", 0, None),
            (ev_legacy, "491-legacy", 3, "LegacyOutage"),
        ):
            await conn.execute(
                text(
                    "INSERT INTO outbox_event (id, workspace_id, event_type, aggregate_type, aggregate_id, occurred_at, created_at, correlation_id, idempotency_key, schema_version, payload, available_at, status, attempts, last_error_code) "
                    "VALUES (:id, :ws, 'bot.paused', 'bot_control', :aid, :occ, :occ, :cid, :ik, 1, CAST(:pl AS jsonb), :occ, 'DEAD', :att, :err)"
                ),
                {"id": eid, "ws": ws_a, "aid": uuid4(), "occ": t0, "cid": uuid4(), "ik": ik, "pl": json.dumps({"reason": ik}), "att": att, "err": err},
            )
        await conn.execute(
            text(
                "INSERT INTO owner_notification_recipient_manifest (id, workspace_id, outbox_event_id, recipient_count, created_at) "
                "VALUES (:m1, :ws, :e1, 1, :now), (:m2, :ws, :e2, 2, :now)"
            ),
            {"m1": man_single, "e1": ev_single, "m2": man_mixed, "e2": ev_mixed, "ws": ws_a, "now": t0},
        )
        await conn.execute(
            text(
                "INSERT INTO owner_notification_delivery (id, workspace_id, manifest_id, outbox_event_id, telegram_binding_id, membership_id, state, attempts, available_at, completed_at, last_error_code) "
                "VALUES "
                "(:d1, :ws, :m1, :e1, :b1, :mem1, 'DEAD', 2, :now, :now, 'TELEGRAM_DEFINITIVE_REJECTION'), "
                "(:d2, :ws, :m2, :e2, :b1, :mem1, 'DEAD', 2, :now, :now, 'TELEGRAM_OUTCOME_UNKNOWN'), "
                "(:d3, :ws, :m2, :e2, :b2, :mem2, 'DEAD', 3, :now, :now, 'TELEGRAM_DEFINITIVE_REJECTION')"
            ),
            {
                "d1": uuid4(), "d2": uuid4(), "d3": uuid4(),
                "ws": ws_a, "m1": man_single, "m2": man_mixed,
                "e1": ev_single, "e2": ev_mixed,
                "b1": b_a1, "b2": b_a2, "mem1": m_a1, "mem2": m_a2, "now": t0,
            },
        )
        await conn.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_b)})
        await conn.execute(
            text(
                "INSERT INTO outbox_event (id, workspace_id, event_type, aggregate_type, aggregate_id, occurred_at, created_at, correlation_id, idempotency_key, schema_version, payload, available_at, status, attempts, last_error_code) "
                "VALUES (:id, :ws, 'bot.paused', 'bot_control', :aid, :occ, :occ, :cid, '491-b', 1, CAST(:pl AS jsonb), :occ, 'DEAD', 5, 'ErrB')"
            ),
            {"id": ev_b, "ws": ws_b, "aid": uuid4(), "occ": t0, "cid": uuid4(), "pl": json.dumps({"reason": "ws-b"})},
        )

    # 1. Verify crypidian_admin_web cannot SELECT manifest directly
    async with web_sessions() as s:
        await s.execute(text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_a)})
        await s.execute(text("SELECT set_config('app.membership_id', :m, true)"), {"m": str(m_a1)})
        try:
            await s.execute(text("SELECT id FROM public.owner_notification_recipient_manifest LIMIT 1"))
            raise AssertionError("crypidian_admin_web must not SELECT manifest directly")
        except ProgrammingError:
            await s.rollback()

    # 2. Verify list_operational_alerts under crypidian_admin_web merges delivery projection
    async with UnitOfWork(web_sessions, workspace_id=ws_a, actor_membership_id=m_a1) as unit:
        alerts = await list_operational_alerts(unit.session, workspace_id=ws_a, include_delivered=True, limit=20)
        by_id = {a.event_id: a for a in alerts}
        assert by_id[ev_single].attempts == 2
        assert by_id[ev_single].last_error_code == "TELEGRAM_DEFINITIVE_REJECTION"
        assert by_id[ev_mixed].attempts == 5
        assert by_id[ev_mixed].last_error_code == "MULTIPLE_DELIVERY_ERRORS"
        assert by_id[ev_legacy].attempts == 3
        assert by_id[ev_legacy].last_error_code == "LegacyOutage"
        assert ev_b not in by_id

        # Cross-workspace projection call returns 0 rows
        cross = (
            await unit.session.execute(
                text("SELECT * FROM public.wp04f_project_legacy_alert_delivery(:ws, :ids)"),
                {"ws": ws_b, "ids": [ev_b]},
            )
        ).all()
        assert cross == []

    # Xóa fixture notification để thử downgrade hợp lệ; migration o1 từ chối nếu còn evidence.
    async with seed_eng.begin() as conn:
        for workspace in (ws_a, ws_b):
            await conn.execute(
                text("SELECT set_config('app.workspace_id', :ws, true)"),
                {"ws": str(workspace)},
            )
            await conn.execute(
                text("DELETE FROM owner_notification_delivery WHERE workspace_id = :ws"),
                {"ws": workspace},
            )
            await conn.execute(
                text(
                    "DELETE FROM owner_notification_recipient_manifest "
                    "WHERE workspace_id = :ws"
                ),
                {"ws": workspace},
            )

    await seed_eng.dispose()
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

        # Test downgrade -> upgrade cycle cleanly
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
                "o8c9d0e1f2a3",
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
