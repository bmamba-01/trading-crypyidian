"""Compose PostgreSQL E2E cho CRY-536 (SEC-01b): RLS market của backtest_worker."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from scripts.docker_image import build_image_reference, ensure_image_available


def test_sec01b_backtest_worker_market_rls_e2e() -> None:
    """E2E Postgres thật: backtest_worker đọc đúng workspace, cô lập chéo, không ghi dư."""
    repo_root = Path(__file__).resolve().parents[2]
    compose_file = repo_root / "compose.yaml"
    project_name = f"crypidian-sec01b-bw-{uuid4().hex[:10]}"
    image = build_image_reference(repo_root)
    ws_a = str(uuid4())
    ws_b = str(uuid4())
    env = os.environ.copy()
    env["APP_IMAGE"] = image
    env["CRYPIDIAN_APP_IMAGE"] = image
    env["COMPOSE_PROJECT_NAME"] = project_name
    env["E2E_WS_A"] = ws_a
    env["E2E_WS_B"] = ws_b

    ensure_image_available(repo_root, image)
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
        "--profile",
        "learning",
        "--project-name",
        project_name,
        "-f",
        str(compose_file),
    ]

    seed_workspace_script = """
import asyncio, os
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID
from sqlalchemy import text
from trading_bot.adapters.database.engine import (
    create_database_engine,
    create_session_factory,
    database_url_from_secret,
)

async def main():
    url = database_url_from_secret(
        username=os.environ["TRADING_BOT_DATABASE_USER"],
        password_file=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]),
        host="postgres",
        database="crypidian",
    )
    engine = create_database_engine(url)
    sessions = create_session_factory(engine)
    async with sessions() as session, session.begin():
        for tag, ws_str in (("A", os.environ["E2E_WS_A"]), ("B", os.environ["E2E_WS_B"])):
            await session.execute(
                text(
                    "INSERT INTO workspace (id, name, slug, mode, status) "
                    "VALUES (:id, :name, :slug, 'PAPER', 'ACTIVE')"
                ),
                {"id": UUID(ws_str), "name": f"WS {tag}", "slug": f"ws-{tag.lower()}-{ws_str[:8]}"},
            )
    await engine.dispose()
    print("WS_OK")

asyncio.run(main())
"""

    seed_script = """
import asyncio, hashlib, os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4
from trading_bot.adapters.database.engine import (
    create_database_engine,
    create_session_factory,
    database_url_from_secret,
)
from trading_bot.adapters.database.models import MarketBar, MarketInstrument, MarketRawReference
from trading_bot.application.outbox import UnitOfWork

async def main():
    url = database_url_from_secret(
        username=os.environ["TRADING_BOT_DATABASE_USER"],
        password_file=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]),
        host="postgres",
        database="crypidian",
    )
    engine = create_database_engine(url)
    sessions = create_session_factory(engine)
    start = datetime(2026, 11, 3, tzinfo=UTC)
    for tag, ws_str in (("A", os.environ["E2E_WS_A"]), ("B", os.environ["E2E_WS_B"])):
        ws = UUID(ws_str)
        inst_id = uuid4()
        raw_id = uuid4()
        sym = f"BTC{tag}USDT"
        async with UnitOfWork(sessions, workspace_id=ws) as uow:
            uow.session.add(MarketInstrument(
                id=inst_id, workspace_id=ws, source="BINANCE_USDM",
                idempotency_key=f"inst-{tag}", symbol=sym, base_asset="BTC", quote_asset="USDT",
                tick_size=Decimal("0.1"), quantity_step=Decimal("0.001"), min_notional=Decimal("5"),
                status="TRADING", revision=1, checksum="a"*64,
                event_at=start, received_at=start, available_at=start,
            ))
            uow.session.add(MarketRawReference(
                id=raw_id, workspace_id=ws, source="BINANCE_USDM_REST_BACKFILL",
                idempotency_key=f"raw-{tag}", object_key=f"fixture/{tag}",
                checksum="b"*64, byte_length=0, content_type="application/json",
            ))
            await uow.session.flush()
            for idx in range(2):
                opened = start + timedelta(hours=idx)
                closed = opened + timedelta(hours=1) - timedelta(milliseconds=1)
                cursor = f"{tag}:1h:{opened.isoformat()}"
                uow.session.add(MarketBar(
                    id=uuid4(), workspace_id=ws, instrument_id=inst_id, symbol=sym,
                    timeframe="1h", source="BINANCE_USDM_REST_BACKFILL",
                    logical_key=f"1h:{opened.isoformat()}", idempotency_key=cursor,
                    revision=1, checksum=hashlib.sha256(cursor.encode()).hexdigest(),
                    raw_reference_id=raw_id, source_cursor=cursor,
                    open_time=opened, close_time=closed, event_at=closed,
                    received_at=closed, available_at=closed,
                    open=Decimal("100"), high=Decimal("101"), low=Decimal("99"),
                    close=Decimal("100.5"), volume=Decimal("1"), quote_volume=Decimal("100"),
                    is_closed=True,
                ))
    await engine.dispose()
    print("SEED_OK")

asyncio.run(main())
"""

    verify_script = """
import asyncio, os
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from trading_bot.adapters.database.engine import (
    create_database_engine,
    create_session_factory,
    database_url_from_secret,
)
from trading_bot.adapters.database.repositories.market_data import MarketDataRepository
from trading_bot.application.outbox import UnitOfWork

async def check_ws(sessions, ws_str, expected_symbol, expected_bars):
    ws = UUID(ws_str)
    async with UnitOfWork(sessions, workspace_id=ws) as uow:
        role = await uow.session.scalar(text("SELECT current_user"))
        assert role == "crypidian_backtest_worker", role
        insts = (
            await uow.session.execute(text("SELECT symbol FROM public.market_instrument"))
        ).scalars().all()
        start = datetime(2026, 11, 3, tzinfo=UTC)
        end = datetime(2026, 11, 4, tzinfo=UTC)
        bars = await MarketDataRepository(uow.session).list_bars(
            workspace_id=ws,
            symbol=expected_symbol,
            timeframe="1h",
            start=start,
            end=end,
            as_of=end,
        )
        funding_cnt = await uow.session.scalar(text("SELECT count(*) FROM public.market_funding"))
        assert funding_cnt == 0
        if expected_bars > 0:
            assert insts == [expected_symbol], insts
            assert len(bars) == expected_bars, len(bars)
        else:
            assert insts == [], insts
            assert bars == [], bars

async def check_no_write(sessions, ws_str):
    ws = UUID(ws_str)
    for table in ("market_bar", "market_instrument", "market_funding"):
        async with UnitOfWork(sessions, workspace_id=ws) as uow:
            try:
                await uow.session.execute(text(f'DELETE FROM public."{table}"'))
            except DBAPIError:
                await uow.session.rollback()
            else:
                raise AssertionError(f"backtest_worker không được phép DELETE {table}")

async def main():
    mode = os.environ["VERIFY_MODE"]
    url = database_url_from_secret(
        username=os.environ["TRADING_BOT_DATABASE_USER"],
        password_file=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]),
        host="postgres",
        database="crypidian",
    )
    engine = create_database_engine(url)
    sessions = create_session_factory(engine)
    if mode == "after_upgrade":
        await check_ws(sessions, os.environ["E2E_WS_A"], "BTCAUSDT", 2)
        await check_ws(sessions, os.environ["E2E_WS_B"], "BTCBUSDT", 2)
        await check_no_write(sessions, os.environ["E2E_WS_A"])
    elif mode == "after_downgrade":
        await check_ws(sessions, os.environ["E2E_WS_A"], "BTCAUSDT", 0)
    await engine.dispose()
    print(f"VERIFY_OK:{mode}")

asyncio.run(main())
"""

    try:
        subprocess.run(
            [*base_cmd, "up", "-d", "--wait", "--wait-timeout", "180", "postgres"],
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
        subprocess.run(
            [*base_cmd, "run", "--rm", "--no-deps", "migrator", "alembic", "check"],
            cwd=repo_root,
            env=env,
            check=True,
        )
        heads = subprocess.run(
            [*base_cmd, "run", "--rm", "--no-deps", "migrator", "alembic", "heads"],
            cwd=repo_root,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        assert heads.stdout.count("(head)") == 1, heads.stdout
        assert "4c9e2a1b7d08 (head)" in heads.stdout, heads.stdout

        ws_out = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "-e",
                "E2E_WS_A",
                "-e",
                "E2E_WS_B",
                "migrator",
                "/app/.venv/bin/python",
                "-c",
                seed_workspace_script,
            ],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
        )
        assert ws_out.returncode == 0, f"{ws_out.stdout}\n{ws_out.stderr}"
        assert "WS_OK" in ws_out.stdout

        seed_out = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "-e",
                "E2E_WS_A",
                "-e",
                "E2E_WS_B",
                "ingestion-worker",
                "/app/.venv/bin/python",
                "-c",
                seed_script,
            ],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
        )
        assert seed_out.returncode == 0, f"{seed_out.stdout}\n{seed_out.stderr}"
        assert "SEED_OK" in seed_out.stdout

        for mode in ("after_upgrade",):
            verify_out = subprocess.run(
                [
                    *base_cmd,
                    "run",
                    "--rm",
                    "--no-deps",
                    "-e",
                    "E2E_WS_A",
                    "-e",
                    "E2E_WS_B",
                    "-e",
                    f"VERIFY_MODE={mode}",
                    "backtest-worker",
                    "/app/.venv/bin/python",
                    "-c",
                    verify_script,
                ],
                cwd=repo_root,
                env=env,
                capture_output=True,
                text=True,
            )
            assert verify_out.returncode == 0, f"{verify_out.stdout}\n{verify_out.stderr}"
            assert f"VERIFY_OK:{mode}" in verify_out.stdout

        subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "migrator",
                "alembic",
                "downgrade",
                "3b8d5f2a9c14",
            ],
            cwd=repo_root,
            env=env,
            check=True,
        )
        down_out = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "-e",
                "E2E_WS_A",
                "-e",
                "E2E_WS_B",
                "-e",
                "VERIFY_MODE=after_downgrade",
                "backtest-worker",
                "/app/.venv/bin/python",
                "-c",
                verify_script,
            ],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
        )
        assert down_out.returncode == 0, f"{down_out.stdout}\n{down_out.stderr}"
        assert "VERIFY_OK:after_downgrade" in down_out.stdout

        subprocess.run(
            [*base_cmd, "run", "--rm", "--no-deps", "migrator", "alembic", "upgrade", "head"],
            cwd=repo_root,
            env=env,
            check=True,
        )
        reup_out = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "-e",
                "E2E_WS_A",
                "-e",
                "E2E_WS_B",
                "-e",
                "VERIFY_MODE=after_upgrade",
                "backtest-worker",
                "/app/.venv/bin/python",
                "-c",
                verify_script,
            ],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
        )
        assert reup_out.returncode == 0, f"{reup_out.stdout}\n{reup_out.stderr}"
        assert "VERIFY_OK:after_upgrade" in reup_out.stdout
    finally:
        subprocess.run(
            [*base_cmd, "down", "-v", "--remove-orphans"],
            cwd=repo_root,
            env=env,
            check=False,
        )
