"""Unit tests cho CRY-490 (WP-04F/Review3): Allowlist đa workspace cho signal-worker."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from trading_bot.app import create_app
from trading_bot.config.settings import AppSettings


def _base_signal_settings(tmp_path: Path, **overrides: object) -> AppSettings:
    token_file = tmp_path / "tg_token"
    token_file.write_text("123456:ABCDEF", encoding="utf-8")
    db_pw_file = tmp_path / "db_pw"
    db_pw_file.write_text("secret", encoding="utf-8")
    defaults: dict[str, object] = {
        "process_role": "signal-worker",
        "app_env": "local",
        "trading_mode": "PAPER",
        "database_user": "crypidian_signal_worker",
        "database_password_file": db_pw_file,
        "signal_workspace_id": uuid4(),
        "telegram_bot_token_file": token_file,
    }
    defaults.update(overrides)
    return AppSettings(**defaults)  # type: ignore[arg-type]


def test_signal_notification_workspace_ids_validation_and_backward_compat(tmp_path: Path) -> None:
    ws1, ws2, ws3 = uuid4(), uuid4(), uuid4()
    single = _base_signal_settings(tmp_path, signal_workspace_id=ws1)
    assert single.signal_notification_workspace_ids == ()
    assert single.effective_signal_notification_workspace_ids() == (ws1,)

    multi = _base_signal_settings(
        tmp_path,
        signal_workspace_id=ws1,
        signal_notification_workspace_ids=f" {ws2} , {ws3} ",
    )
    assert multi.signal_notification_workspace_ids == (ws2, ws3)
    assert multi.effective_signal_notification_workspace_ids() == (ws2, ws3)

    # Reject empty element, zero UUID, duplicate, invalid UUID, and wrong process_role
    for bad in (
        f"{ws1},,{ws2}",
        "00000000-0000-0000-0000-000000000000",
        f"{ws1},{ws1}",
        "not-a-uuid",
    ):
        with pytest.raises(ValueError, match="signal_notification_workspace_ids|UUID"):
            _base_signal_settings(tmp_path, signal_notification_workspace_ids=bad)

    db_pw_file = tmp_path / "db_pw_admin"
    db_pw_file.write_text("secret", encoding="utf-8")
    with pytest.raises(ValueError, match="signal-worker"):
        AppSettings(
            process_role="admin-web",
            app_env="local",
            trading_mode="PAPER",
            database_user="crypidian_admin_web",
            database_password_file=db_pw_file,
            signal_notification_workspace_ids=str(ws1),  # type: ignore[arg-type]
        )


def test_signal_worker_lifespan_spawns_and_monitors_per_workspace_alert_consumers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws1, ws2 = uuid4(), uuid4()
    settings = _base_signal_settings(
        tmp_path,
        signal_workspace_id=ws1,
        signal_notification_workspace_ids=f"{ws1},{ws2}",
        signal_worker_tick_seconds=0.1,
    )

    class _FakeSignalWorker:
        def __init__(self, *args: object, **kwargs: object) -> None:
            del args, kwargs
            self.last_tick_succeeded = True
            self.last_tick_at = datetime.now(UTC)
            self.last_error_code = None

        async def run(self, stopping: asyncio.Event) -> None:
            await stopping.wait()

    class _FakeTradeWorker(_FakeSignalWorker):
        pass

    created_consumers: list[tuple[UUID, object]] = []

    class _FakeAlertConsumer:
        def __init__(
            self,
            sessions: object,
            *,
            workspace_id: UUID,
            **kwargs: object,
        ) -> None:
            del sessions, kwargs
            self.workspace_id = workspace_id
            self.last_tick_succeeded = False
            self.last_tick_at: datetime | None = None
            self.last_error_code: str | None = None
            created_consumers.append((workspace_id, self))

        async def run(self, stopping: asyncio.Event) -> None:
            # Workspace 1 errors once but stays alive; Workspace 2 succeeds cleanly
            if self.workspace_id == ws1:
                self.last_tick_succeeded = False
                self.last_error_code = "SimulatedWorkspaceError"
            else:
                self.last_tick_succeeded = True
                self.last_tick_at = datetime.now(UTC)
                self.last_error_code = None
            await stopping.wait()

    monkeypatch.setattr("trading_bot.app.TelegramTradeResultWorker", _FakeTradeWorker)
    monkeypatch.setattr("trading_bot.app.OperationalAlertOutboxConsumer", _FakeAlertConsumer)

    async def _db_ok() -> bool:
        return True

    app = create_app(
        settings=settings,
        session_factory=object(),  # type: ignore[arg-type]
        signal_worker_factory=_FakeSignalWorker,
    )

    with TestClient(app) as client:
        app.state.database_probe = _db_ok
        workers = app.state.operational_alert_workers
        tasks = app.state.operational_alert_worker_tasks
        assert set(workers) == {ws1, ws2}
        assert set(tasks) == {ws1, ws2}

        # Give tasks one event-loop turn to execute
        resp = client.get("/health/ready")
        assert resp.status_code in (200, 503)
        body = resp.json()
        assert body["status"] in ("not_ready", "degraded")

        # Mark ws1 healthy too -> /health/ready returns 200 ready
        workers[ws1].last_tick_succeeded = True
        workers[ws1].last_tick_at = datetime.now(UTC)
        workers[ws1].last_error_code = None
        workers[ws2].last_tick_succeeded = True
        workers[ws2].last_tick_at = datetime.now(UTC)
        workers[ws2].last_error_code = None
        ready = client.get("/health/ready")
        assert ready.status_code == 200
        assert ready.json()["status"] == "ready"
