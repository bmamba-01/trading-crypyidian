"""Compose E2E cho cấu hình egress/secret Live, chỉ dùng tệp giả và không chạy container."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SYNTHETIC_IMAGE = (
    "ghcr.io/crypidian/app@sha256:1111111111111111111111111111111111111111111111111111111111111111"
)


def _render_production_compose(project_dir: Path, secret_dir: Path) -> dict:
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


def test_live_gateway_is_the_only_service_with_binance_secrets_and_exchange_network(
    tmp_path: Path,
) -> None:
    """Chỉ execution-gateway có secret Binance/egress; profile vẫn mặc định khóa Live."""
    (tmp_path / "binance_api_key").write_text("SYNTHETIC_ONLY_API_KEY", encoding="utf-8")
    (tmp_path / "binance_api_secret").write_text("SYNTHETIC_ONLY_API_SECRET", encoding="utf-8")
    local_secrets = tmp_path / ".secrets"
    local_secrets.mkdir()
    (local_secrets / "garage.env").write_text(
        "GARAGE_ADMIN_TOKEN=synthetic-only\n", encoding="utf-8"
    )

    config = _render_production_compose(tmp_path, tmp_path)
    services = config["services"]
    egress_services = [
        name
        for name, service in services.items()
        if "exchange_egress_prod" in (service.get("networks") or {})
    ]
    secret_services = []
    for name, service in services.items():
        refs = {
            (secret["source"] if isinstance(secret, dict) else secret)
            for secret in service.get("secrets") or []
        }
        if refs.intersection({"binance_live_api_key", "binance_live_api_secret"}):
            secret_services.append(name)

    assert egress_services == ["execution-gateway"]
    assert secret_services == ["execution-gateway"]
    assert config["networks"]["backend_prod"]["internal"] is True
    assert config["networks"]["exchange_egress_prod"]["external"] is True
    assert config["networks"]["exchange_egress_prod"]["name"] == "synthetic-binance-egress"
    assert config["networks"]["source_egress_prod"]["external"] is True
    assert config["networks"]["web_ingress_prod"]["external"] is True

    gateway = services["execution-gateway"]
    assert set(gateway["networks"]) == {"backend_prod", "exchange_egress_prod"}
    gateway_env = gateway["environment"]
    assert gateway_env["TRADING_BOT_LIVE_DISPATCH_LOCKED"] == "true"
    assert gateway_env["TRADING_BOT_TRADING_MODE"] == "PAPER"
    assert set(gateway_env["TRADING_BOT_EXCHANGE_HOST_ALLOWLIST"].split(",")) == {
        "https://fapi.binance.com",
        "wss://fstream.binance.com",
    }

    for name, service in services.items():
        if name == "execution-gateway":
            continue
        assert "exchange_egress_prod" not in (service.get("networks") or {})
        refs = {
            (secret["source"] if isinstance(secret, dict) else secret)
            for secret in service.get("secrets") or []
        }
        assert not refs.intersection({"binance_live_api_key", "binance_live_api_secret"})

    assert set(services["admin-web"]["networks"]) == {"backend_prod"}
    assert set(services["reverse-proxy"]["networks"]) == {
        "backend_prod",
        "web_ingress_prod",
    }
