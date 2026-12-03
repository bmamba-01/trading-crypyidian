from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
_COPY_IGNORED = {
    ".git",
    ".env",
    ".secrets",
    ".superpowers",
    ".venv",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "__pycache__",
    "dist",
    "build",
}
_DOCKER_ENVIRONMENT_KEYS = {
    "PATH",
    "HOME",
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_CONFIG",
    "DOCKER_TLS",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
    "XDG_RUNTIME_DIR",
}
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


def _run_setup(environment: dict[str, str], repo_root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(repo_root / "scripts" / "setup_local.py")],
        cwd=repo_root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=900,
    )


def _compose(
    environment: dict[str, str], repo_root: Path, *arguments: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "compose", "--profile", "paper", *arguments],
        cwd=repo_root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )


def _compose_rows(environment: dict[str, str], repo_root: Path) -> list[dict[str, object]]:
    result = _compose(environment, repo_root, "ps", "--all", "--format", "json")
    assert result.returncode == 0, f"docker compose ps exited {result.returncode}"
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def _postgres_container_id(environment: dict[str, str], repo_root: Path) -> str:
    rows = _compose_rows(environment, repo_root)
    row = next(item for item in rows if item.get("Service") == "postgres")
    return str(row["ID"])


def test_local_setup_creates_paper_stack_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_name = f"crypidian-local-setup-{uuid.uuid4().hex[:10]}"
    monkeypatch.setenv("TRADING_BOT_DATABASE_PASSWORD", "local-setup-e2e-canary")
    environment = {
        key: value for key, value in os.environ.items() if key in _DOCKER_ENVIRONMENT_KEYS
    }
    environment["COMPOSE_PROJECT_NAME"] = project_name
    environment["TRADING_BOT_WEB_PORT"] = str(_available_port())
    repo_root = tmp_path / "repo"

    def ignore_local_state(_directory: str, names: list[str]) -> set[str]:
        return {
            name
            for name in names
            if name in _COPY_IGNORED or (name.startswith(".env.") and name != ".env.example")
        }

    shutil.copytree(REPO_ROOT, repo_root, ignore=ignore_local_state)
    assert "TRADING_BOT_DATABASE_PASSWORD" not in environment
    assert not (repo_root / ".env").exists()
    assert not (repo_root / ".secrets").exists()

    try:
        first = _run_setup(environment, repo_root)
        assert first.returncode == 0, f"local setup exited {first.returncode}"
        first_postgres_id = _postgres_container_id(environment, repo_root)

        marker_create = _compose(
            environment,
            repo_root,
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            "crypidian_admin",
            "-d",
            "crypidian",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            "CREATE TABLE public.local_setup_e2e_volume_marker (value text PRIMARY KEY); "
            "INSERT INTO public.local_setup_e2e_volume_marker(value) VALUES ('persisted');",
        )
        assert marker_create.returncode == 0

        second = _run_setup(environment, repo_root)
        assert second.returncode == 0, f"second local setup exited {second.returncode}"
        assert _postgres_container_id(environment, repo_root) == first_postgres_id

        marker_read = _compose(
            environment,
            repo_root,
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            "crypidian_admin",
            "-d",
            "crypidian",
            "-Atc",
            "SELECT value FROM public.local_setup_e2e_volume_marker",
        )
        assert marker_read.returncode == 0
        assert marker_read.stdout.strip() == "persisted"

        marker_drop = _compose(
            environment,
            repo_root,
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            "crypidian_admin",
            "-d",
            "crypidian",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            "DROP TABLE public.local_setup_e2e_volume_marker",
        )
        assert marker_drop.returncode == 0

        heads = _compose(
            environment, repo_root, "run", "--rm", "--no-deps", "migrator", "alembic", "heads"
        )
        current = _compose(
            environment, repo_root, "run", "--rm", "--no-deps", "migrator", "alembic", "current"
        )
        check = _compose(
            environment, repo_root, "run", "--rm", "--no-deps", "migrator", "alembic", "check"
        )
        assert heads.returncode == current.returncode == check.returncode == 0
        assert sum("(head)" in line for line in heads.stdout.splitlines()) == 1
        assert "(head)" in current.stdout

        resolved_config = _compose(environment, repo_root, "config", "--format", "json")
        assert resolved_config.returncode == 0
        services = json.loads(resolved_config.stdout)["services"]
        assert all(
            services[service]["environment"]["TRADING_BOT_TRADING_MODE"] == "PAPER"
            for service in PAPER_SERVICES
        )

        counts = _compose(
            environment,
            repo_root,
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
            "(SELECT count(*) FROM bot_instance)::text || '|' || "
            "(SELECT count(*) FROM user_account)::text",
        )
        assert counts.returncode == 0
        assert counts.stdout.strip() == "0|0|0"
    finally:
        if shutil.which("docker") is not None:
            subprocess.run(
                ["docker", "compose", "--profile", "paper", "down", "--volumes"],
                cwd=repo_root,
                env=environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=180,
            )
