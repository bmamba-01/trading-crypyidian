from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PAPER_SERVICES = (
    "admin-web",
    "trading-runtime",
    "execution-gateway",
    "ingestion-worker",
    "trainer-worker",
)


def _available_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _run_setup(environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "setup_local.py")],
        cwd=REPO_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=900,
    )


def _compose(environment: dict[str, str], *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "compose", "--profile", "paper", *arguments],
        cwd=REPO_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )


def _compose_rows(environment: dict[str, str]) -> list[dict[str, object]]:
    result = _compose(environment, "ps", "--all", "--format", "json")
    assert result.returncode == 0, f"docker compose ps exited {result.returncode}"
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def _postgres_container_id(environment: dict[str, str]) -> str:
    rows = _compose_rows(environment)
    row = next(item for item in rows if item.get("Service") == "postgres")
    return str(row["ID"])


def test_local_setup_creates_paper_stack_and_is_idempotent() -> None:
    project_name = f"crypidian-local-setup-{uuid.uuid4().hex[:10]}"
    environment = os.environ.copy()
    environment["COMPOSE_PROJECT_NAME"] = project_name
    environment["TRADING_BOT_WEB_PORT"] = str(_available_port())

    try:
        first = _run_setup(environment)
        assert first.returncode == 0, f"local setup exited {first.returncode}"
        first_postgres_id = _postgres_container_id(environment)

        second = _run_setup(environment)
        assert second.returncode == 0, f"second local setup exited {second.returncode}"
        assert _postgres_container_id(environment) == first_postgres_id

        heads = _compose(environment, "run", "--rm", "--no-deps", "migrator", "alembic", "heads")
        current = _compose(
            environment, "run", "--rm", "--no-deps", "migrator", "alembic", "current"
        )
        check = _compose(environment, "run", "--rm", "--no-deps", "migrator", "alembic", "check")
        assert heads.returncode == current.returncode == check.returncode == 0
        assert sum("(head)" in line for line in heads.stdout.splitlines()) == 1
        assert "(head)" in current.stdout

        resolved_config = _compose(environment, "config", "--format", "json")
        assert resolved_config.returncode == 0
        services = json.loads(resolved_config.stdout)["services"]
        assert all(
            services[service]["environment"]["TRADING_BOT_TRADING_MODE"] == "PAPER"
            for service in PAPER_SERVICES
        )

        counts = _compose(
            environment,
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            "crypidian_admin",
            "-d",
            "crypidian",
            "-Atc",
            "SELECT (SELECT count(*) FROM workspace)::text || '|' || "
            "(SELECT count(*) FROM bot_instance)::text",
        )
        assert counts.returncode == 0
        assert counts.stdout.strip() == "0|0"
    finally:
        if shutil.which("docker") is not None:
            subprocess.run(
                ["docker", "compose", "--profile", "paper", "down", "--volumes"],
                cwd=REPO_ROOT,
                env=environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=180,
            )
