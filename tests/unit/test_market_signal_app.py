from __future__ import annotations

import asyncio
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from trading_bot.app import create_app
from trading_bot.config.settings import AppSettings

WORKSPACE = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")


@pytest.mark.asyncio
async def test_market_signal_process_wires_its_own_worker_and_readiness() -> None:
    class Worker:
        last_tick_succeeded = False

        async def run(self, stopping: asyncio.Event) -> None:
            self.last_tick_succeeded = True
            await stopping.wait()

    worker = Worker()
    factory_calls: list[dict[str, object]] = []

    def factory(**kwargs):
        factory_calls.append(kwargs)
        return worker

    app = create_app(
        AppSettings(
            app_env="test",
            process_role="market-signal-worker",
            market_signal_workspace_id=WORKSPACE,
        ),
        session_factory=object(),  # type: ignore[arg-type]
        database_probe=lambda: _ready(),
        market_signal_worker_factory=factory,
    )

    with TestClient(app) as client:
        assert client.get("/health/ready").json() == {"status": "ready"}

    assert {getattr(route, "path", None) for route in app.routes} == {
        "/health/live",
        "/health/ready",
    }
    assert len(factory_calls) == 1
    assert factory_calls[0]["workspace_id"] == WORKSPACE
    assert "sender" not in factory_calls[0]


async def _ready() -> bool:
    return True


class _IdleWorker:
    last_tick_succeeded = True

    async def run(self, stopping: asyncio.Event) -> None:
        await stopping.wait()


@pytest.mark.asyncio
async def test_market_signal_process_also_runs_signal_outcome_worker() -> None:
    """CRY-430: worker chấm kết quả tín hiệu chạy cùng tiến trình, cùng workspace."""
    outcome_calls: list[dict[str, object]] = []

    def outcome_factory(**kwargs):
        outcome_calls.append(kwargs)
        return _IdleWorker()

    app = create_app(
        AppSettings(
            app_env="test",
            process_role="market-signal-worker",
            market_signal_workspace_id=WORKSPACE,
            signal_outcome_tick_seconds=120,
        ),
        session_factory=object(),  # type: ignore[arg-type]
        database_probe=lambda: _ready(),
        market_signal_worker_factory=lambda **_: _IdleWorker(),
        signal_outcome_worker_factory=outcome_factory,
    )
    with TestClient(app) as client:
        assert client.get("/health/ready").json() == {"status": "ready"}
        assert app.state.signal_outcome_task is not None
    assert len(outcome_calls) == 1
    assert outcome_calls[0]["workspace_id"] == WORKSPACE
    assert outcome_calls[0]["tick_seconds"] == 120


@pytest.mark.asyncio
async def test_signal_outcome_worker_can_be_disabled() -> None:
    def outcome_factory(**_kwargs):
        raise AssertionError("không được tạo worker khi tắt")

    app = create_app(
        AppSettings(
            app_env="test",
            process_role="market-signal-worker",
            market_signal_workspace_id=WORKSPACE,
            signal_outcome_tick_seconds=0,
        ),
        session_factory=object(),  # type: ignore[arg-type]
        database_probe=lambda: _ready(),
        market_signal_worker_factory=lambda **_: _IdleWorker(),
        signal_outcome_worker_factory=outcome_factory,
    )
    with TestClient(app) as client:
        assert client.get("/health/ready").json() == {"status": "ready"}
        assert getattr(app.state, "signal_outcome_task", None) is None


@pytest.mark.asyncio
async def test_signal_worker_starts_and_stops_alert_consumer_per_configured_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_a = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    workspace_b = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
    alert_calls: list[dict[str, object]] = []

    class AlertWorker(_IdleWorker):
        def __init__(self, *, workspace_id: UUID) -> None:
            self.workspace_id = workspace_id
            self.last_tick_succeeded = True
            self.stopped = False

        async def run(self, stopping: asyncio.Event) -> None:
            await stopping.wait()
            self.stopped = True

    class AlertConsumer(AlertWorker):
        def __init__(self, _session_factory, *, workspace_id: UUID, **kwargs: object) -> None:
            del _session_factory, kwargs
            alert_calls.append({"workspace_id": workspace_id})
            super().__init__(workspace_id=workspace_id)

    monkeypatch.setattr("trading_bot.app.OperationalAlertOutboxConsumer", AlertConsumer)

    app = create_app(
        AppSettings(
            app_env="local",
            process_role="signal-worker",
            signal_workspace_id=workspace_a,
            signal_notification_workspace_ids=f"{workspace_a},{workspace_b}",
            signal_worker_local_recording_sender=True,
            telegram_trade_results_enabled=False,
            telegram_report_interval_minutes=0,
        ),
        session_factory=object(),  # type: ignore[arg-type]
        database_probe=lambda: _ready(),
        signal_worker_factory=lambda **_: _IdleWorker(),
    )

    with TestClient(app) as client:
        assert client.get("/health/ready").json() == {"status": "ready"}
        workers = list(app.state.operational_alert_workers.values())
        assert [worker.workspace_id for worker in workers] == [workspace_a, workspace_b]
        assert (
            app.state.operational_alert_worker is app.state.operational_alert_workers[workspace_a]
        )
        assert len(app.state.operational_alert_worker_tasks) == 2

    assert [call["workspace_id"] for call in alert_calls] == [workspace_a, workspace_b]
    assert all(worker.stopped for worker in app.state.operational_alert_workers.values())
    assert all(task.done() for task in app.state.operational_alert_worker_tasks.values())


@pytest.mark.asyncio
async def test_alert_worker_failure_isolated_and_reported_without_exposing_workspace_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_a = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    workspace_b = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")

    class AlertWorker:
        last_tick_succeeded = True

        def __init__(self, workspace_id: UUID) -> None:
            self.workspace_id = workspace_id

        async def run(self, stopping: asyncio.Event) -> None:
            if self.workspace_id == workspace_a:
                try:
                    raise RuntimeError("simulated workspace-specific worker failure")
                except RuntimeError as error:
                    self.last_tick_succeeded = False
                    self.last_error_code = type(error).__name__
            await stopping.wait()

    class AlertConsumer(AlertWorker):
        def __init__(self, _session_factory, *, workspace_id: UUID, **kwargs: object) -> None:
            del _session_factory, kwargs
            super().__init__(workspace_id)

    monkeypatch.setattr("trading_bot.app.OperationalAlertOutboxConsumer", AlertConsumer)
    app = create_app(
        AppSettings(
            app_env="local",
            process_role="signal-worker",
            signal_workspace_id=workspace_a,
            signal_notification_workspace_ids=f"{workspace_a},{workspace_b}",
            signal_worker_local_recording_sender=True,
            telegram_trade_results_enabled=False,
            telegram_report_interval_minutes=0,
        ),
        session_factory=object(),  # type: ignore[arg-type]
        database_probe=lambda: _ready(),
        signal_worker_factory=lambda **_: _IdleWorker(),
    )

    with TestClient(app) as client:
        response = client.get("/health/ready")
        assert response.status_code == 503
        assert response.json() == {
            "status": "not_ready",
            "pending": ["operational_alert_workers"],
            "reasons": {"operational_alert_workers": "1_NOT_READY"},
        }
        assert not app.state.operational_alert_worker_tasks[workspace_a].done()
        assert not app.state.operational_alert_worker_tasks[workspace_b].done()
        assert str(workspace_a) not in response.text
        assert str(workspace_b) not in response.text
        assert "SimulatedWorkspaceError" not in response.text
