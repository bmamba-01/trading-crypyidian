"""Compose PostgreSQL E2E cho SEC-01b (CRY-128): grant trực tiếp & tách crypidian_app."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from scripts.docker_image import build_image_reference


def test_sec01b_operational_grants_e2e() -> None:
    """E2E Compose Postgres: kiểm chứng crypidian_app hết quyền bảng vận hành, runtime chạy thật."""
    repo_root = Path(__file__).resolve().parents[2]
    compose_file = repo_root / "compose.yaml"
    project_name = f"crypidian-sec01b-{uuid4().hex[:10]}"
    image = build_image_reference(repo_root)
    env = os.environ.copy()
    env["APP_IMAGE"] = image
    env["CRYPIDIAN_APP_IMAGE"] = image
    env["COMPOSE_PROJECT_NAME"] = project_name

    subprocess.run(["docker", "build", "-t", image, "."], cwd=repo_root, check=True)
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

    probe_script = """
import asyncio, os
from pathlib import Path
from uuid import uuid4
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from trading_bot.adapters.database.engine import create_database_engine, database_url_from_secret

OPERATIONAL_TABLES = (
    "outbox_event",
    "consumer_receipt",
    "market_instrument",
    "market_raw_reference",
    "market_bar",
    "market_funding",
    "market_open_interest",
    "ingestion_cursor",
    "ingestion_gap",
    "feature_snapshot",
    "risk_reservation",
    "trade_plan",
    "risk_decision",
    "order_intent",
    "exchange_order",
    "fill",
    "position_event",
    "trade",
    "trade_cost",
    "paper_account_seed",
    "backtest_run",
    "backtest_trial",
    "backtest_report",
    "backtest_scenario",
    "backtest_trade_outcome",
)

async def main():
    url = database_url_from_secret(
        username=os.environ["TRADING_BOT_DATABASE_USER"],
        password_file=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]),
        host=os.environ.get("TRADING_BOT_DATABASE_HOST", "postgres"),
        database=os.environ.get("TRADING_BOT_DATABASE_NAME", "crypidian"),
    )
    engine = create_database_engine(url)
    async with engine.begin() as conn:
        # 1. crypidian_trading_runtime không còn kế thừa crypidian_app
        inherits = (
            await conn.execute(
                text("SELECT pg_has_role('crypidian_trading_runtime', 'crypidian_app', 'USAGE')")
            )
        ).scalar_one()
        assert inherits is False, inherits

        # 2. crypidian_app không còn bất kỳ DML nào trên 25 bảng vận hành
        for table in OPERATIONAL_TABLES:
            for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                has_priv = (
                    await conn.execute(
                        text("SELECT has_table_privilege('crypidian_app', :tbl, :priv)"),
                        {"tbl": f"public.{table}", "priv": priv},
                    )
                ).scalar_one()
                assert has_priv is False, (table, priv)

        # 3. SET LOCAL ROLE crypidian_app bị từ chối dưới crypidian_trading_runtime
        try:
            await conn.execute(text("SET LOCAL ROLE crypidian_app"))
            raise AssertionError("Phải chặn SET LOCAL ROLE crypidian_app")
        except DBAPIError:
            pass

    async with engine.begin() as conn:
        # 4. crypidian_trading_runtime vẫn có quyền trực tiếp trên outbox/market/feature/ledger
        for table, priv in (
            ("outbox_event", "SELECT"),
            ("outbox_event", "INSERT"),
            ("outbox_event", "UPDATE"),
            ("consumer_receipt", "SELECT"),
            ("consumer_receipt", "INSERT"),
            ("market_bar", "SELECT"),
            ("feature_snapshot", "INSERT"),
            ("risk_reservation", "SELECT"),
            ("risk_reservation", "INSERT"),
            ("trade_plan", "INSERT"),
            ("order_intent", "INSERT"),
            ("paper_account_seed", "SELECT"),
        ):
            ok = (
                await conn.execute(
                    text(
                        "SELECT has_table_privilege('crypidian_trading_runtime', :tbl, :priv)"
                    ),
                    {"tbl": f"public.{table}", "priv": priv},
                )
            ).scalar_one()
            assert ok is True, (table, priv)

        # risk_reservation chỉ có UPDATE theo cột status (không còn UPDATE toàn bảng qua app)
        col_ok = (
            await conn.execute(
                text(
                    "SELECT has_column_privilege("
                    "'crypidian_trading_runtime', 'public.risk_reservation', 'status', 'UPDATE')"
                )
            )
        ).scalar_one()
        assert col_ok is True

        # 5. Không thể INSERT market_bar, DELETE outbox_event hay UPDATE toàn bảng risk_reservation
        for table, priv in (
            ("market_bar", "INSERT"),
            ("outbox_event", "DELETE"),
            ("risk_reservation", "UPDATE"),
            ("backtest_run", "SELECT"),
        ):
            denied = (
                await conn.execute(
                    text(
                        "SELECT has_table_privilege('crypidian_trading_runtime', :tbl, :priv)"
                    ),
                    {"tbl": f"public.{table}", "priv": priv},
                )
            ).scalar_one()
            assert denied is False, (table, priv)

        # 6. Policy workspace_isolation đã thu hẹp khỏi PUBLIC
        pub_policies = (
            await conn.execute(
                text(
                    "SELECT tablename FROM pg_policies "
                    "WHERE schemaname = 'public' AND policyname = 'workspace_isolation' "
                    "AND tablename = ANY(:tables) AND 'public' = ANY(roles::text[])"
                ),
                {"tables": list(OPERATIONAL_TABLES)},
            )
        ).scalars().all()
        assert pub_policies == [], pub_policies

    await engine.dispose()
    print("SEC01B_E2E_OK")

asyncio.run(main())
"""

    try:
        subprocess.run(
            [*base_cmd, "up", "-d", "--wait", "postgres", "db-provisioner"],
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
        heads_out = subprocess.run(
            [*base_cmd, "run", "--rm", "--no-deps", "migrator", "alembic", "heads"],
            cwd=repo_root,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        assert heads_out.stdout.strip().count("(head)") == 1, heads_out.stdout
        assert "o1b2c3d4e5f6 (head)" in heads_out.stdout

        out = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "trading-runtime",
                "/app/.venv/bin/python",
                "-c",
                probe_script,
            ],
            cwd=repo_root,
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert out.returncode == 0, f"STDOUT:\n{out.stdout}\nSTDERR:\n{out.stderr}"
        assert "SEC01B_E2E_OK" in out.stdout

        # Kiểm tra downgrade -> re-upgrade hoạt động sạch sẽ
        subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "migrator",
                "alembic",
                "downgrade",
                "n7b8c9d0e1f2",
            ],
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
    finally:
        subprocess.run(
            [*base_cmd, "down", "-v", "--remove-orphans"],
            cwd=repo_root,
            env=env,
            check=False,
        )
