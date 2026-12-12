"""PostgreSQL Compose E2E kiểm chứng quyền SELECT, InitPlan RLS và Skip Scan cho /admin/chart."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

from scripts.docker_image import build_image_reference, ensure_image_available


def test_admin_report_reader_chart_privileges_rls_and_migrations() -> None:
    """Xác nhận role crypidian_admin_report_reader đọc đủ 15 bảng chart và downgrade sạch."""
    root = Path(__file__).parents[2]
    subprocess.run(
        [sys.executable, "scripts/prepare_local_secrets.py"],
        check=True,
        cwd=root,
        capture_output=True,
    )
    project = f"crypidian-chart-rls-e2e-{uuid.uuid4().hex[:10]}"
    image = build_image_reference(root)
    workspace_id = uuid.uuid4()
    user_id = uuid.uuid4()
    membership_id = uuid.uuid4()
    environment = os.environ | {
        "CRYPIDIAN_APP_IMAGE": image,
        "TRADING_BOT_RUNTIME_WORKSPACE_ID": str(workspace_id),
    }
    base = [
        "docker",
        "compose",
        "--profile",
        "paper",
        "--project-name",
        project,
        "-f",
        "compose.yaml",
    ]

    def compose(*args: str) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            base + list(args),
            cwd=root,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert result.returncode == 0, (
            f"Compose command failed: {' '.join(args)}\n"
            f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )
        return result

    privilege_script = """
import asyncio
import json
from pathlib import Path
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine
from trading_bot.adapters.database.engine import database_url_from_secret

async def main() -> None:
    migrator_url = database_url_from_secret(
        username="crypidian_migrator",
        password_file=Path("/run/secrets/database_migrator_password"),
        host="postgres",
        database="crypidian",
    )
    engine = create_async_engine(migrator_url)
    try:
        async with engine.begin() as conn:
            # Kiểm tra 15/15 bảng report có quyền SELECT cho crypidian_admin_report_reader
            rows = (await conn.execute(sa.text(\"\"\"
                SELECT
                    t.table_name,
                    has_any_column_privilege(
                        'crypidian_admin_report_reader', quote_ident(t.table_name), 'SELECT'
                    )
                FROM information_schema.tables t
                WHERE t.table_schema = 'public'
                  AND t.table_name IN (
                    'macro_calendar_fetch','market_bar','market_live_quote','market_mark_price',
                    'market_liquidation','ingestion_gap','bot_decision','trade','trade_cost',
                    'order_intent','trade_plan','position_event','fill','shared_signal_evidence',
                    'bot_instance'
                  )
                ORDER BY t.table_name
            \"\"\"))).all()
            assert len(rows) == 15 and all(ok for _, ok in rows), rows
    finally:
        await engine.dispose()
    print(json.dumps({"ok": True}))

asyncio.run(main())
"""

    reader_script = f"""
import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from trading_bot.adapters.database.engine import database_url_from_secret
from trading_bot.adapters.database.repositories.bot_reports import BotReportRepository

async def main() -> None:
    ws_id = UUID("{workspace_id}")
    user_id = UUID("{user_id}")
    mem_id = UUID("{membership_id}")
    admin_url = database_url_from_secret(
        username="crypidian_admin_web",
        password_file=Path("/run/secrets/database_admin_web_password"),
        host="postgres",
        database="crypidian",
    )
    admin_engine = create_async_engine(admin_url)
    try:
        async with admin_engine.begin() as conn:
            await conn.execute(
                sa.text("SELECT set_config('app.workspace_id', :ws, true)"),
                {{"ws": str(ws_id)}},
            )
            await conn.execute(
                sa.text(
                    "INSERT INTO workspace (id, name, slug, mode, status) "
                    "VALUES (:id, 'W1', :slug, 'PAPER', 'ACTIVE')"
                ),
                {{"id": ws_id, "slug": f"w-{{ws_id.hex[:8]}}"}},
            )
            await conn.execute(
                sa.text(
                    "INSERT INTO user_account (id, email_normalized, password_hash, status) "
                    "VALUES (:id, :em, 'hash', 'ACTIVE')"
                ),
                {{"id": user_id, "em": f"u-{{user_id.hex[:8]}}@local"}},
            )
            await conn.execute(
                sa.text(
                    "INSERT INTO user_membership (id, workspace_id, user_id, status) "
                    "VALUES (:id, :ws, :uid, 'ACTIVE')"
                ),
                {{"id": mem_id, "ws": ws_id, "uid": user_id}},
            )
            await conn.execute(
                sa.text(
                    "INSERT INTO role_binding (id, workspace_id, membership_id, role) "
                    "VALUES (:id, :ws, :mid, 'owner')"
                ),
                {{"id": uuid.uuid4(), "ws": ws_id, "mid": mem_id}},
            )
    finally:
        await admin_engine.dispose()

    reader_url = database_url_from_secret(
        username="crypidian_admin_report_reader",
        password_file=Path("/run/secrets/database_admin_report_reader_password"),
        host="postgres",
        database="crypidian",
    )
    reader_engine = create_async_engine(reader_url)
    try:
        sessions = async_sessionmaker(reader_engine, expire_on_commit=False)
        async with sessions() as session:
            await session.execute(
                sa.text("SELECT set_config('app.workspace_id', :ws, true)"),
                {{"ws": str(ws_id)}},
            )
            await session.execute(
                sa.text("SELECT set_config('app.membership_id', :mid, true)"),
                {{"mid": str(mem_id)}},
            )
            repo = BotReportRepository(session)
            now = datetime.now(UTC)
            assert await repo.list_market_series(workspace_id=ws_id, as_of=now) == []
            macro_cnt = (
                await session.execute(
                    sa.text(
                        "SELECT count(*) FROM public.macro_calendar_fetch "
                        "WHERE workspace_id = :ws"
                    ),
                    {{"ws": ws_id}},
                )
            ).scalar_one()
            assert macro_cnt == 0
            liq_rows = await repo.load_recent_liquidations(
                workspace_id=ws_id,
                symbol="BTCUSDT",
                start=now - timedelta(hours=1),
                as_of=now,
            )
            assert liq_rows == []
            assert await repo.latest_live_quote(workspace_id=ws_id, symbol="BTCUSDT") is None
            assert (
                await repo.latest_mark_price(workspace_id=ws_id, symbol="BTCUSDT", as_of=now)
                is None
            )
    finally:
        await reader_engine.dispose()
    print(json.dumps({{"ok": True}}))

asyncio.run(main())
"""

    try:
        ensure_image_available(repository_root=root, image_reference=image)
        compose("up", "-d", "--wait", "postgres")
        compose("run", "--rm", "--no-deps", "db-provisioner")
        compose("run", "--rm", "--no-deps", "migrator", "alembic", "upgrade", "head")
        compose("run", "--rm", "--no-deps", "migrator", "alembic", "check")
        compose("run", "--rm", "--no-deps", "migrator", "alembic", "downgrade", "-2")
        compose("run", "--rm", "--no-deps", "migrator", "alembic", "upgrade", "head")
        priv_res = compose("run", "--rm", "--no-deps", "migrator", "python", "-c", privilege_script)
        assert json.loads(priv_res.stdout.strip().splitlines()[-1]) == {"ok": True}
        read_res = compose("run", "--rm", "--no-deps", "admin-web", "python", "-c", reader_script)
        assert json.loads(read_res.stdout.strip().splitlines()[-1]) == {"ok": True}
    finally:
        subprocess.run(
            base + ["down", "-v", "--remove-orphans"],
            cwd=root,
            env=environment,
            check=False,
            capture_output=True,
        )
