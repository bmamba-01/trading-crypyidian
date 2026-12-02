"""Compose PostgreSQL E2E cho CRY-134 (SEC-04/05/06): migrator non-superuser, timeout, DDL."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from scripts.docker_image import build_image_reference


def test_sec04_05_06_db_hardening_e2e() -> None:
    """E2E Compose Postgres: migrator không superuser chạy head, pg_db_role_setting & DDL log."""
    repo_root = Path(__file__).resolve().parents[2]
    compose_file = repo_root / "compose.yaml"
    project_name = f"crypidian-sec040506-{uuid4().hex[:10]}"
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

    verify_script = """
import asyncio, os
from pathlib import Path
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
    async with engine.begin() as conn:
        # 1. SEC-04: crypidian_migrator không superuser, không bypassrls, không createdb
        role_flags = (
            await conn.execute(
                text(
                    "SELECT rolsuper, rolbypassrls, rolcreatedb, rolcanlogin "
                    "FROM pg_roles WHERE rolname = 'crypidian_migrator'"
                )
            )
        ).one()
        assert tuple(role_flags) == (False, False, False, True), tuple(role_flags)

        # 2. SEC-06: pg_db_role_setting có timeout cho các role chính
        rows = (
            await conn.execute(
                text(
                    "SELECT r.rolname, s.setconfig "
                    "FROM pg_db_role_setting s "
                    "JOIN pg_roles r ON r.oid = s.setrole "
                    "WHERE r.rolname IN ("
                    "'crypidian_migrator', 'crypidian_admin_web', "
                    "'crypidian_trading_runtime', 'crypidian_execution_gateway', "
                    "'crypidian_ingestion_worker')"
                )
            )
        ).all()
        by_role = {name: set(cfg or []) for name, cfg in rows}
        for role_name, expected in (
            ("crypidian_migrator", "statement_timeout=120s"),
            ("crypidian_admin_web", "statement_timeout=30s"),
            ("crypidian_trading_runtime", "statement_timeout=15s"),
            ("crypidian_execution_gateway", "lock_timeout=5s"),
            ("crypidian_ingestion_worker", "statement_timeout=60s"),
        ):
            assert expected in by_role.get(role_name, set()), (role_name, by_role.get(role_name))

        # 3. SEC-06 / SEC-05: log_statement=ddl và password_encryption=scram-sha-256
        log_stmt = (await conn.execute(text("SHOW log_statement"))).scalar_one()
        pw_enc = (await conn.execute(text("SHOW password_encryption"))).scalar_one()
        assert log_stmt == "ddl", log_stmt
        assert pw_enc == "scram-sha-256", pw_enc

    await engine.dispose()
    print("SEC04_05_06_E2E_OK")

asyncio.run(main())
"""

    try:
        subprocess.run(
            [*base_cmd, "up", "-d", "--wait", "postgres", "db-provisioner"],
            cwd=repo_root,
            env=env,
            check=True,
        )
        # Chạy alembic upgrade head bằng container migrator (crypidian_migrator, non-superuser)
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

        out = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "migrator",
                "/app/.venv/bin/python",
                "-c",
                verify_script,
            ],
            cwd=repo_root,
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert out.returncode == 0, f"STDOUT:\n{out.stdout}\nSTDERR:\n{out.stderr}"
        assert "SEC04_05_06_E2E_OK" in out.stdout
    finally:
        subprocess.run(
            [*base_cmd, "down", "-v", "--remove-orphans"],
            cwd=repo_root,
            env=env,
            check=False,
        )
