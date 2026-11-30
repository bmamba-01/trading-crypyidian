"""Unit tests cho migration quyền DELETE derivatives_snapshot và chế độ cảnh báo local/PAPER."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from trading_bot.adapters.telegram.recording_sender import RecordingTelegramSender
from trading_bot.app import _build_telegram_sender
from trading_bot.config.settings import AppSettings

ROOT = Path(__file__).resolve().parents[2]
MIGRATION_PATH = ROOT / "migrations" / "versions" / "f3a4b5c6d7e8_wp07b_derivatives_delete_acl.py"


def test_derivatives_delete_acl_migration_chains_and_grants_scoped_delete() -> None:
    content = MIGRATION_PATH.read_text(encoding="utf-8")
    assert 'revision: str = "f3a4b5c6d7e8"' in content
    assert 'down_revision: str | None = "e2f3a4b5c6d7"' in content
    assert "GRANT DELETE ON TABLE" in content
    assert "derivatives_snapshot_writer_delete" in content
    assert "expires_at <= clock_timestamp()" in content
    assert "REVOKE DELETE ON TABLE" in content
    assert "DROP POLICY IF EXISTS" in content


def test_local_recording_sender_allowed_only_for_local_paper_signal_worker() -> None:
    ws = uuid4()
    valid = AppSettings(
        app_env="local",
        trading_mode="PAPER",
        process_role="signal-worker",
        signal_workspace_id=ws,
        signal_worker_local_recording_sender=True,
        operational_alerts_enabled=True,
    )
    assert valid.signal_worker_local_recording_sender is True
    assert valid.operational_alerts_enabled is True

    with pytest.raises(ValidationError):
        AppSettings(
            app_env="production",
            trading_mode="PAPER",
            process_role="signal-worker",
            signal_workspace_id=ws,
            telegram_bot_token_reference="telegram-bot-token",
            signal_worker_local_recording_sender=True,
        )

    with pytest.raises(ValidationError):
        AppSettings(
            app_env="local",
            trading_mode="LIVE",
            process_role="signal-worker",
            signal_workspace_id=ws,
            telegram_bot_token_file=Path("/run/secrets/telegram_bot_token"),
            signal_worker_local_recording_sender=True,
        )

    with pytest.raises(ValidationError):
        AppSettings(
            app_env="local",
            trading_mode="PAPER",
            process_role="admin-web",
            signal_worker_local_recording_sender=True,
        )


def test_build_telegram_sender_respects_local_recording_flag(tmp_path: Path) -> None:
    empty_token = tmp_path / "telegram_bot_token"
    empty_token.write_text("", encoding="utf-8")
    ws = uuid4()

    local_settings = AppSettings(
        app_env="local",
        trading_mode="PAPER",
        process_role="signal-worker",
        signal_workspace_id=ws,
        telegram_bot_token_file=empty_token,
        signal_worker_local_recording_sender=True,
    )
    sender = _build_telegram_sender(local_settings, required=True)
    assert isinstance(sender, RecordingTelegramSender)

    strict_settings = AppSettings(
        app_env="local",
        trading_mode="PAPER",
        process_role="signal-worker",
        signal_workspace_id=ws,
        telegram_bot_token_file=empty_token,
        signal_worker_local_recording_sender=False,
    )
    with pytest.raises(RuntimeError, match="Telegram Bot API token"):
        _build_telegram_sender(strict_settings, required=True)
