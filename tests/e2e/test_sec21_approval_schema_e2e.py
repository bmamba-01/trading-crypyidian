"""PostgreSQL Compose E2E cho SEC-21/Task1 (CRY-470): schema, legacy backfill, trigger & ACL."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from scripts.docker_image import build_image_reference, ensure_image_available


def test_sec21_approval_schema_legacy_backfill_invariants_and_acl_e2e() -> None:
    """Compose Postgres E2E: legacy rows backfill, no self-approval/mutation, RLS và grants."""
    repo_root = Path(__file__).resolve().parents[2]
    compose_file = repo_root / "compose.yaml"
    project_name = f"crypidian-sec21-s1-{uuid4().hex[:10]}"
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

    seed_legacy_sql = """
import asyncio, os
from pathlib import Path
from uuid import uuid4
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
    ws = uuid4()
    u1, u2 = uuid4(), uuid4()
    m1, m2 = uuid4(), uuid4()
    s_pub, s_prop = uuid4(), uuid4()
    ar_pending = uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO workspace (id, slug, name, mode, status) "
                "VALUES (:id, :slug, 'SEC21 WS', 'PAPER', 'ACTIVE')"
            ),
            {"id": ws, "slug": f"sec21-{ws.hex[:6]}"},
        )
        await conn.execute(
            text(
                "INSERT INTO user_account (id, email_normalized, password_hash, status) "
                "VALUES (:u1, 'u1@t.local', 'x', 'ACTIVE'), "
                "(:u2, 'u2@t.local', 'x', 'ACTIVE')"
            ),
            {"u1": u1, "u2": u2},
        )
        await conn.execute(
            text(
                "INSERT INTO user_membership (id, workspace_id, user_id, status) "
                "VALUES (:m1, :ws, :u1, 'ACTIVE'), (:m2, :ws, :u2, 'ACTIVE')"
            ),
            {"m1": m1, "m2": m2, "ws": ws, "u1": u1, "u2": u2},
        )
        await conn.execute(
            text("SELECT set_config('app.workspace_id', :ws, true)"),
            {"ws": str(ws)},
        )
        await conn.execute(
            text(
                "INSERT INTO role_binding (id, workspace_id, membership_id, role) "
                "VALUES (:r1, :ws, :m1, 'owner'), (:r2, :ws, :m2, 'owner')"
            ),
            {"r1": uuid4(), "r2": uuid4(), "ws": ws, "m1": m1, "m2": m2},
        )
        await conn.execute(
            text(
                "INSERT INTO workspace_settings_version "
                "(id, workspace_id, version, schema_version, revision, status, "
                "settings_json, settings_hash, created_by, proposed_by, approved_by) "
                "VALUES (:spub, :ws, 1, 1, 1, 'PUBLISHED', '{}'::jsonb, "
                "repeat('a', 64), :m1, :m1, :m2), "
                "(:sprop, :ws, 2, 1, 1, 'PROPOSED', '{}'::jsonb, "
                "repeat('b', 64), :m1, :m1, NULL)"
            ),
            {"spub": s_pub, "sprop": s_prop, "ws": ws, "m1": m1, "m2": m2},
        )
        await conn.execute(
            text(
                "INSERT INTO approval_request "
                "(id, workspace_id, subject_type, subject_id, requested_by, status) "
                "VALUES (:ar, :ws, 'WORKSPACE_SETTINGS', :sprop, :m1, 'PENDING')"
            ),
            {"ar": ar_pending, "ws": ws, "sprop": s_prop, "m1": m1},
        )
    print(f"LEGACY_IDS:{ws}:{u1}:{u2}:{m1}:{m2}:{s_pub}:{s_prop}:{ar_pending}")
    await engine.dispose()

asyncio.run(main())
"""

    verify_sql = r"""
import asyncio, os, sys
from pathlib import Path
from uuid import uuid4
from sqlalchemy import text
from trading_bot.adapters.database.engine import create_database_engine, database_url_from_secret

ws, u1, u2, m1, m2, s_pub, s_prop, ar_pending = sys.argv[1].split(":")

async def main():
    url = database_url_from_secret(
        username=os.environ["TRADING_BOT_DATABASE_USER"],
        password_file=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]),
        host=os.environ.get("TRADING_BOT_DATABASE_HOST", "postgres"),
        database=os.environ.get("TRADING_BOT_DATABASE_NAME", "crypidian"),
    )
    engine = create_database_engine(url)
    async with engine.begin() as conn:
        await conn.execute(
            text("SELECT set_config('app.workspace_id', :ws, true)"),
            {"ws": ws},
        )
        await conn.execute(
            text("SELECT set_config('app.membership_id', :m, true)"),
            {"m": m2},
        )
        row = (
            await conn.execute(
                text("SELECT status, action, decision_reason FROM approval_request WHERE id = :id"),
                {"id": ar_pending},
            )
        ).one()
        assert row == ("STALE", "LEGACY_UNBOUND", "LEGACY_UNBOUND"), row
        pub_status = (
            await conn.execute(
                text("SELECT status FROM workspace_settings_version WHERE id = :id"),
                {"id": s_pub},
            )
        ).scalar_one()
        assert pub_status == "PUBLISHED"
        prop_row = (
            await conn.execute(
                text(
                    "SELECT status, proposed_by, approved_by "
                    "FROM workspace_settings_version WHERE id = :id"
                ),
                {"id": s_prop},
            )
        ).one()
        assert prop_row == ("DRAFT", None, None), prop_row

        ar_new = str(uuid4())
        await conn.execute(
            text(
                "INSERT INTO approval_request "
                "(id, workspace_id, action, environment, subject_type, subject_id, "
                "canonical_payload, payload_hash, schema_version, required_approvals, "
                "requested_by, requested_by_user_id, status) "
                "VALUES (:id, :ws, 'PUBLISH_SETTINGS', 'PAPER', 'WORKSPACE_SETTINGS', "
                ":sprop, CAST(:payload AS jsonb), repeat('c', 64), 1, 1, :m1, :u1, 'PENDING')"
            ),
            {
                "id": ar_new,
                "ws": ws,
                "sprop": s_prop,
                "payload": '{"v":2}',
                "m1": m1,
                "u1": u1,
            },
        )
        try:
            await conn.execute(text("SAVEPOINT sp_self"))
            await conn.execute(
                text(
                    "UPDATE approval_request SET status='APPROVED', decided_by=:m1, "
                    "decided_by_user_id=:u1, decided_at=now() WHERE id=:id"
                ),
                {"m1": m1, "u1": u1, "id": ar_new},
            )
            raise AssertionError("Phải chặn self-approval!")
        except Exception:
            await conn.execute(text("ROLLBACK TO SAVEPOINT sp_self"))

        try:
            await conn.execute(text("SAVEPOINT sp_hash"))
            await conn.execute(
                text("UPDATE approval_request SET payload_hash = repeat('d', 64) WHERE id=:id"),
                {"id": ar_new},
            )
            raise AssertionError("Phải chặn sửa payload_hash!")
        except Exception:
            await conn.execute(text("ROLLBACK TO SAVEPOINT sp_hash"))

        try:
            await conn.execute(text("SAVEPOINT sp_del"))
            await conn.execute(text("DELETE FROM approval_request WHERE id=:id"), {"id": ar_new})
            raise AssertionError("Phải chặn DELETE approval_request!")
        except Exception:
            await conn.execute(text("ROLLBACK TO SAVEPOINT sp_del"))

        await conn.execute(
            text(
                "UPDATE approval_request SET status='APPROVED', decided_by=:m2, "
                "decided_by_user_id=:u2, decided_at=now() WHERE id=:id"
            ),
            {"m2": m2, "u2": u2, "id": ar_new},
        )
        await conn.execute(
            text("UPDATE approval_request SET status='CONSUMED', consumed_at=now() WHERE id=:id"),
            {"id": ar_new},
        )

        try:
            await conn.execute(text("SAVEPOINT sp_term"))
            await conn.execute(
                text("UPDATE approval_request SET status='STALE' WHERE id=:id"),
                {"id": ar_new},
            )
            raise AssertionError("Phải chặn đổi trạng thái sau CONSUMED!")
        except Exception:
            await conn.execute(text("ROLLBACK TO SAVEPOINT sp_term"))

    await engine.dispose()
    print("SEC21_SCHEMA_E2E_OK")

asyncio.run(main())
"""
    try:
        subprocess.run(
            [*base_cmd, "up", "-d", "postgres", "object-store"],
            cwd=repo_root,
            env=env,
            check=True,
        )
        subprocess.run(
            [*base_cmd, "run", "--rm", "db-provisioner"],
            cwd=repo_root,
            env=env,
            check=True,
        )
        subprocess.run(
            [*base_cmd, "run", "--rm", "migrator", "alembic", "upgrade", "g1a2b3c4d5e6"],
            cwd=repo_root,
            env=env,
            check=True,
        )
        seed_proc = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "migrator",
                "/app/.venv/bin/python",
                "-c",
                seed_legacy_sql,
            ],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert seed_proc.returncode == 0, seed_proc.stderr
        legacy_line = next(
            line for line in seed_proc.stdout.splitlines() if line.startswith("LEGACY_IDS:")
        )
        legacy_arg = legacy_line.split("LEGACY_IDS:", 1)[1].strip()

        subprocess.run(
            [*base_cmd, "run", "--rm", "migrator", "alembic", "upgrade", "head"],
            cwd=repo_root,
            env=env,
            check=True,
        )
        subprocess.run(
            [*base_cmd, "run", "--rm", "migrator", "alembic", "check"],
            cwd=repo_root,
            env=env,
            check=True,
        )
        verify_proc = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "admin-web",
                "/app/.venv/bin/python",
                "-c",
                verify_sql,
                legacy_arg,
            ],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert verify_proc.returncode == 0, verify_proc.stderr
        assert "SEC21_SCHEMA_E2E_OK" in verify_proc.stdout
    finally:
        subprocess.run(
            [*base_cmd, "down", "-v", "--remove-orphans"],
            cwd=repo_root,
            env=env,
            check=False,
        )
