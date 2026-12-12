from __future__ import annotations

import asyncio
import threading
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import trading_bot.app as app_module
from trading_bot.config.settings import AppSettings


def test_trading_runtime_starts_and_stops_archive_worker(monkeypatch: Any) -> None:
    workspace_id = uuid4()
    sessions = object()

    class ArchiveWorker:
        def __init__(self, session_factory: object, **kwargs: object) -> None:
            self.session_factory = session_factory
            self.kwargs = kwargs
            self.started = threading.Event()
            self.stopped = threading.Event()

        async def run(self, stopping: asyncio.Event) -> None:
            self.started.set()
            await stopping.wait()
            self.stopped.set()

    async def skip_paper_runtime(_application: object, **_: object) -> None:
        return None

    monkeypatch.setattr(app_module, "ArchiveOnlyOutboxConsumer", ArchiveWorker)
    monkeypatch.setattr(app_module, "_start_paper_runtime", skip_paper_runtime)
    app = app_module.create_app(
        AppSettings(process_role="trading-runtime", runtime_workspace_id=workspace_id),
        session_factory=sessions,  # type: ignore[arg-type]
    )

    with TestClient(app):
        worker = app.state.outbox_archive_worker
        task = app.state.outbox_archive_task
        assert isinstance(worker, ArchiveWorker)
        assert worker.started.wait(timeout=1)
        assert worker.session_factory is sessions
        assert worker.kwargs["workspace_id"] == workspace_id
        assert task.get_name() == "outbox-archive-only-worker"
        assert not task.done()

    assert worker.stopped.is_set()
    assert task.done()


def test_trading_runtime_stops_archive_worker_when_paper_startup_fails(monkeypatch: Any) -> None:
    workspace_id = uuid4()
    workers: list[object] = []

    class ArchiveWorker:
        def __init__(self, _session_factory: object, **_kwargs: object) -> None:
            self.stopped = threading.Event()

        async def run(self, stopping: asyncio.Event) -> None:
            await stopping.wait()
            self.stopped.set()

    async def fail_paper_runtime(_application: object, **_kwargs: object) -> None:
        raise RuntimeError("synthetic paper startup failure")

    def make_archive_worker(session_factory: object, **kwargs: object) -> ArchiveWorker:
        worker = ArchiveWorker(session_factory, **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr(app_module, "ArchiveOnlyOutboxConsumer", make_archive_worker)
    monkeypatch.setattr(app_module, "_start_paper_runtime", fail_paper_runtime)
    app = app_module.create_app(
        AppSettings(process_role="trading-runtime", runtime_workspace_id=workspace_id),
        session_factory=object(),  # type: ignore[arg-type]
    )

    with pytest.raises(RuntimeError, match="synthetic paper startup failure"):
        with TestClient(app):
            raise AssertionError("paper startup must fail in this test")

    assert len(workers) == 1
    assert workers[0].stopped.is_set()  # type: ignore[attr-defined]
