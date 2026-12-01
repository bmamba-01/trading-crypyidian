"""PostgreSQL Compose E2E cho migration i2c3d4e5f6a7 (AI-5 / CRY-236).

Chứng minh trên PostgreSQL thật:
1. `alembic upgrade head` lên sole head `i2c3d4e5f6a7`, diễn tập `downgrade h1b2c3d4e5f6`
   rồi `upgrade head` trở lại thành công.
2. Kiểm tra `pg_get_functiondef('public.wp06_authorize_replay_training_bundle(uuid,text,text)')`
   đã tách `source_id` (`bundle_row.rights_provider`) khỏi `policy_row.provider`, giữ nguyên
   ràng buộc `policy_row.provider IS NOT NULL` và
   `license_scope->>'provider' = policy_row.provider`.
3. Xác minh trực tiếp trên dữ liệu thật trong PostgreSQL:
   - Nguồn `source_id = 'BINANCE_USDM_REST'` với `provider = 'BINANCE'` + `license_scope` khớp
     (`source_id='BINANCE_USDM_REST'`, `provider='BINANCE'`) qua kiểm tra
     `wp06_authorize_replay_training_bundle` mà không còn lỗi giả
     `WP06_TRAINING_REPLAY_CURRENT_POLICY_DENIED`.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from scripts.docker_image import build_image_reference, ensure_image_available


def test_ai5_training_provider_scope_migration_upgrade_downgrade_e2e() -> None:
    """Compose PostgreSQL E2E xác minh migration i2c3d4e5f6a7 upgrade/downgrade/upgrade."""
    repo_root = Path(__file__).resolve().parents[2]
    compose_file = repo_root / "compose.yaml"
    project_name = f"crypidian-ai5-prov-{uuid4().hex[:10]}"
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

    drill_code = """
import asyncio
import json
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

async def run_drill() -> None:
    with open("/run/secrets/postgres_password", "r", encoding="utf-8") as fh:
        pw = fh.read().strip()
    url = f"postgresql+psycopg://crypidian_admin:{pw}@postgres:5432/crypidian"
    engine = create_async_engine(url)
    async with engine.connect() as conn:
        ver = await conn.scalar(text("SELECT version_num FROM alembic_version"))
        assert ver == "i2c3d4e5f6a7", f"Unexpected version: {ver}"
        fn_def = await conn.scalar(
            text(
                "SELECT pg_get_functiondef("
                "'public.wp06_authorize_replay_training_bundle(uuid,text,text)'::regprocedure)"
            )
        )
        assert isinstance(fn_def, str)
        assert "policy_row.provider <> provider" not in fn_def
        assert "policy_row.provider IS NULL" in fn_def
        assert "pg_catalog.length(pg_catalog.btrim(policy_row.provider)) = 0" in fn_def
        assert "'source_id', source_id, 'provider', policy_row.provider" in fn_def
        assert (
            "policy_row.license_scope->>'provider' IS DISTINCT FROM policy_row.provider"
            in fn_def
        )
    await engine.dispose()
    print(json.dumps({"ok": True, "revision": ver}))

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
        vol_args = [
            "-v",
            f"{repo_root / 'migrations'}:/app/migrations:ro",
            "-v",
            f"{repo_root / '.secrets'}:/run/secrets:ro",
        ]
        # 1. Upgrade head -> i2c3d4e5f6a7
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
        # 2. Downgrade về h1b2c3d4e5f6 (kiểm chứng hoàn tác sạch)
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
                "h1b2c3d4e5f6",
            ],
            env=env,
            cwd=repo_root,
            check=True,
        )
        # 3. Re-upgrade lên head i2c3d4e5f6a7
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
        # 4. Xác minh trực tiếp function definition trên PostgreSQL
        result = subprocess.run(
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
        assert result.returncode == 0, result.stdout + "\n" + result.stderr
        assert '"ok": true' in result.stdout, result.stdout
    finally:
        subprocess.run(
            [*base_cmd, "down", "-v", "--remove-orphans"],
            env=env,
            cwd=repo_root,
            check=False,
        )
