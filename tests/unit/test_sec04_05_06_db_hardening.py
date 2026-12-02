"""Unit tests cho CRY-134 (SEC-04/05/06): migrator không superuser, TLS DB, timeout & log DDL."""

from __future__ import annotations

from pathlib import Path

import pytest
from scripts.prepare_local_secrets import _DATABASE_ROLES, prepare_local_secrets
from scripts.provision_database_roles import (
    DEFAULT_WORKER_TIMEOUTS,
    PROCESS_ROLES,
    ROLE_SESSION_TIMEOUTS,
)

from trading_bot.adapters.database.engine import database_url_from_secret, worker_session_timeouts
from trading_bot.config.settings import AppSettings


def test_sec04_migrator_role_and_compose_non_superuser() -> None:
    """Migrator dùng role crypidian_migrator, không dùng postgres superuser."""
    assert "migrator" in _DATABASE_ROLES
    role_names = {name for name, _ in PROCESS_ROLES}
    assert "crypidian_migrator" in role_names

    compose_path = Path(__file__).parents[2] / "compose.yaml"
    compose_text = compose_path.read_text(encoding="utf-8")
    migrator_block = compose_text.split("\n  migrator:\n", 1)[1].split("\n  db-provisioner:\n", 1)[
        0
    ]
    assert "TRADING_BOT_DATABASE_USER: crypidian_migrator" in migrator_block
    assert (
        "TRADING_BOT_DATABASE_PASSWORD_FILE: /run/secrets/database_migrator_password"
        in migrator_block
    )
    assert "- database_migrator_password" in migrator_block
    assert "postgres_password" not in migrator_block


def test_sec05_production_requires_verify_full_and_rootcert(tmp_path: Path) -> None:
    """Production DB bắt buộc sslmode=verify-full + sslrootcert; URL gắn đủ query TLS."""
    pw = tmp_path / "db_pw"
    pw.write_text("secret-pass", encoding="utf-8")
    ca = tmp_path / "ca.crt"
    ca.write_text(
        "-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----\n", encoding="utf-8"
    )

    with pytest.raises(ValueError, match="verify-full"):
        AppSettings(
            _env_file=None,
            app_env="production",
            allowed_hosts="admin.crypidian.example",
            database_user="crypidian_admin_web",
            database_password_file=pw,
            database_sslmode="require",
            database_sslrootcert=ca,
        )

    with pytest.raises(ValueError, match="TRADING_BOT_DATABASE_SSLROOTCERT"):
        AppSettings(
            _env_file=None,
            app_env="production",
            allowed_hosts="admin.crypidian.example",
            database_user="crypidian_admin_web",
            database_password_file=pw,
            database_sslmode="verify-full",
        )

    ok = AppSettings(
        _env_file=None,
        app_env="production",
        allowed_hosts="admin.crypidian.example",
        database_user="crypidian_admin_web",
        database_password_file=pw,
        database_sslmode="verify-full",
        database_sslrootcert=ca,
    )
    url = database_url_from_secret(
        username="crypidian_admin_web",
        password_file=pw,
        host="db.crypidian.internal",
        database="crypidian",
        sslmode=ok.database_sslmode,
        sslrootcert=ok.database_sslrootcert,
    )
    assert url.query["sslmode"] == "verify-full"
    assert url.query["sslrootcert"] == str(ca)

    hba_path = Path(__file__).parents[2] / "infra/postgres/pg_hba.prod.conf"
    hba_text = hba_path.read_text(encoding="utf-8")
    assert "hostssl all" in hba_text
    assert "scram-sha-256" in hba_text
    assert "hostnossl all" in hba_text


def test_sec06_role_timeouts_and_postgres_ddl_logging(tmp_path: Path) -> None:
    """Timeout theo role (pg_db_role_setting), worker_session_timeouts và log_statement=ddl."""
    assert ROLE_SESSION_TIMEOUTS["crypidian_admin_web"] == ("30s", "5s", "15s")
    assert ROLE_SESSION_TIMEOUTS["crypidian_trading_runtime"] == ("15s", "5s", "10s")
    assert DEFAULT_WORKER_TIMEOUTS == ("60s", "5s", "30s")

    wt = worker_session_timeouts()
    assert wt.lock_timeout_ms == 5_000
    assert wt.idle_in_transaction_timeout_ms == 30_000
    assert wt.statement_timeout_ms == 60_000

    compose_path = Path(__file__).parents[2] / "compose.yaml"
    compose_text = compose_path.read_text(encoding="utf-8")
    postgres_block = compose_text.split("\n  postgres:\n", 1)[1].split("\n  object-store:\n", 1)[0]
    assert "log_statement=ddl" in postgres_block
    assert "password_encryption=scram-sha-256" in postgres_block

    secret_dir = tmp_path / ".secrets"
    prepare_local_secrets(secret_dir)
    assert (secret_dir / "database_migrator_password").exists()
