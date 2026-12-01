"""PostgreSQL Compose E2E cho bảng lưu bền vững nhãn hậu kiểm AI-5 (CRY-236)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from scripts.docker_image import build_image_reference, ensure_image_available


def test_ai5_post_mortem_label_persistence_and_rls_e2e() -> None:
    """Compose PostgreSQL E2E: migrate head, lưu bền nhãn post-mortem, upsert & RLS workspace."""
    repo_root = Path(__file__).resolve().parents[2]
    compose_file = repo_root / "compose.yaml"
    project_name = f"crypidian-ai5-pm-{uuid4().hex[:10]}"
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
import asyncio, os
from pathlib import Path
from uuid import uuid4
from sqlalchemy import text
from trading_bot.adapters.database.engine import (
    create_database_engine,
    create_session_factory,
    database_url_from_secret,
)
from trading_bot.adapters.database.models.entities import Workspace
from trading_bot.application.learning_post_mortem import LearningPostMortemService
from trading_bot.application.outbox import UnitOfWork

async def main():
    url = database_url_from_secret(
        username=os.environ["TRADING_BOT_DATABASE_USER"],
        password_file=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]),
        host=os.environ.get("TRADING_BOT_DATABASE_HOST", "postgres"),
        database=os.environ.get("TRADING_BOT_DATABASE_NAME", "crypidian"),
    )
    engine = create_database_engine(url)
    sessions = create_session_factory(engine)
    ws_a = uuid4()
    ws_b = uuid4()
    trade_id = uuid4()
    bot_id = uuid4()

    async with sessions() as s:
        s.add(Workspace(id=ws_a, slug=f"ws-a-{ws_a.hex[:6]}", name="WS A"))
        s.add(Workspace(id=ws_b, slug=f"ws-b-{ws_b.hex[:6]}", name="WS B"))
        await s.commit()

    svc = LearningPostMortemService()
    async with UnitOfWork(sessions, workspace_id=ws_a) as unit:
        first = await svc.persist_trade_for_ai_retraining(
            session=unit.session,
            workspace_id=ws_a,
            trade_dict={
                "trade_id": str(trade_id),
                "bot_id": str(bot_id),
                "symbol": "BTCUSDT",
                "side": "LONG",
                "gross_pnl": "-100",
                "net_pnl": "-105",
                "exit_reason": "STOP_LOSS",
            },
            override_reason="Nhãn lần 1",
            ingested_by="owner@crypidian.local",
        )
        assert first.deviation_reason == "Nhãn lần 1"

    # Upsert idempotent trên cùng (workspace_id, trade_id)
    async with UnitOfWork(sessions, workspace_id=ws_a) as unit:
        second = await svc.persist_trade_for_ai_retraining(
            session=unit.session,
            workspace_id=ws_a,
            trade_dict={
                "trade_id": str(trade_id),
                "bot_id": str(bot_id),
                "symbol": "BTCUSDT",
                "side": "LONG",
                "gross_pnl": "-100",
                "net_pnl": "-105",
                "exit_reason": "STOP_LOSS",
            },
            override_reason="Nhãn cập nhật lần 2",
            ingested_by="owner@crypidian.local",
        )
        assert second.deviation_reason == "Nhãn cập nhật lần 2"
        items_a = await svc.list_persisted_samples(session=unit.session, workspace_id=ws_a)
        assert len(items_a) == 1
        assert items_a[0].trade_id == trade_id

    # RLS cách ly workspace B
    async with UnitOfWork(sessions, workspace_id=ws_b) as unit:
        items_b = await svc.list_persisted_samples(session=unit.session, workspace_id=ws_b)
        assert items_b == []
        by_id_b = await svc.get_persisted_sample_by_trade_id(
            session=unit.session, workspace_id=ws_b, trade_id=trade_id
        )
        assert by_id_b is None

    await engine.dispose()
    print("AI5_POST_MORTEM_E2E_OK")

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
            [*base_cmd, "run", "--rm", "migrator", "alembic", "upgrade", "head"],
            cwd=repo_root,
            env=env,
            check=True,
        )
        proc = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "admin-web",
                "/app/.venv/bin/python",
                "-c",
                drill_code,
            ],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert "AI5_POST_MORTEM_E2E_OK" in proc.stdout
    finally:
        subprocess.run(
            [*base_cmd, "down", "-v", "--remove-orphans"],
            cwd=repo_root,
            env=env,
            check=False,
        )
