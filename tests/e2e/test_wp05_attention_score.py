"""Compose E2E chặn attention score tự nối vào runtime hoặc execution."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SYNTHETIC_IMAGE = (
    "ghcr.io/crypidian/app@sha256:1111111111111111111111111111111111111111111111111111111111111111"
)


def _production_config(project_dir: Path, secret_dir: Path) -> dict:
    env = {
        key: os.environ[key]
        for key in ("PATH", "HOME", "DOCKER_CONFIG", "DOCKER_HOST", "DOCKER_CONTEXT")
        if os.environ.get(key)
    }
    env.update(
        {
            "CRYPIDIAN_PUBLIC_HOST": "admin.crypidian.example",
            "TRADING_BOT_ALLOWED_HOSTS": "admin.crypidian.example",
            "TRADING_BOT_TRUSTED_PROXY_IPS": "172.28.0.0/16",
            "CRYPIDIAN_PRODUCTION_IMAGE": SYNTHETIC_IMAGE,
            "CRYPIDIAN_LIVE_SECRET_DIR": str(secret_dir),
            "CRYPIDIAN_WEB_INGRESS_NETWORK": "synthetic-web-ingress",
            "CRYPIDIAN_EXCHANGE_EGRESS_NETWORK": "synthetic-binance-egress",
            "CRYPIDIAN_SOURCE_EGRESS_NETWORK": "synthetic-source-egress",
        }
    )
    command = [
        "docker",
        "compose",
        "--project-directory",
        str(project_dir),
        "--profile",
        "production-locked",
        "-f",
        "compose.yaml",
        "-f",
        "deploy/compose.tls.yaml",
        "-f",
        "deploy/compose.production.yaml",
        "config",
        "--format",
        "json",
    ]
    result = subprocess.run(
        command,
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def test_attention_remains_offline_and_cannot_enable_runtime_or_live_execution(
    tmp_path: Path,
) -> None:
    """Render cấu hình mà không chạy container/API và giữ nguyên khóa PAPER/Live."""
    (tmp_path / "binance_api_key").write_text("SYNTHETIC_ONLY_API_KEY", encoding="utf-8")
    (tmp_path / "binance_api_secret").write_text("SYNTHETIC_ONLY_API_SECRET", encoding="utf-8")
    local_secrets = tmp_path / ".secrets"
    local_secrets.mkdir()
    (local_secrets / "garage.env").write_text(
        "GARAGE_ADMIN_TOKEN=synthetic-only\n", encoding="utf-8"
    )

    config = _production_config(tmp_path, tmp_path)

    services = config["services"]
    assert not any("attention" in name.casefold() for name in services)
    assert all(
        "ATTENTION" not in str(service.get("environment") or {}).upper()
        for service in services.values()
    )
    gateway = services["execution-gateway"]
    assert gateway["environment"]["TRADING_BOT_TRADING_MODE"] == "PAPER"
    assert gateway["environment"]["TRADING_BOT_LIVE_DISPATCH_LOCKED"] == "true"
