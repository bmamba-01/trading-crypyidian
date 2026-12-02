"""Kiểm thử đơn vị CRY-496: bot_runtime không chạm bot_decision khi thiếu quyền SELECT."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from trading_bot.adapters.database.repositories.bot_operations import (
    BotOperationsRepository,
)


class _ScalarResult:
    def __init__(self, value: object) -> None:
        self._value = value

    def scalar_one(self) -> object:
        return self._value

    def scalar_one_or_none(self) -> object:
        return self._value

    def first(self) -> object:
        return self._value


@pytest.mark.asyncio
async def test_bot_runtime_falls_back_to_heartbeat_when_postgres_lacks_bot_decision_select(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dưới role crypidian_admin_web (không có SELECT bot_decision), fallback sang heartbeat_at."""
    heartbeat = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
    workspace_id = uuid4()
    bot_id = uuid4()
    executed_sql: list[str] = []

    async def fake_execute(statement: object, *_args: object, **_kwargs: object) -> _ScalarResult:
        sql = str(statement)
        executed_sql.append(sql)
        if "has_table_privilege" in sql:
            return _ScalarResult(False)
        if "bot_runtime_state" in sql:
            return _ScalarResult(("READY", "OK", heartbeat))
        if "bot_runtime_lease" in sql:
            return _ScalarResult(None)
        raise AssertionError(f"Không được truy vấn bảng bị cấm: {sql}")

    session = SimpleNamespace(
        bind=SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
        execute=AsyncMock(side_effect=fake_execute),
    )
    repo = BotOperationsRepository(session)  # type: ignore[arg-type]
    monkeypatch.setattr(
        "trading_bot.adapters.database.repositories.bot_operations.BotRuntimeControlRepository.current_bot",
        AsyncMock(return_value=None),
    )

    runtime = await repo.bot_runtime(workspace_id, bot_id)
    assert runtime.heartbeat_at == heartbeat
    assert runtime.last_tick_at == heartbeat
    assert all("bot_decision" not in sql or "has_table_privilege" in sql for sql in executed_sql)


@pytest.mark.asyncio
async def test_bot_runtime_reads_bot_decision_when_privilege_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Khi role có quyền SELECT trên bot_decision, vẫn lấy max(created_at)."""
    heartbeat = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
    decision_ts = datetime(2026, 12, 2, 10, 5, tzinfo=UTC)
    workspace_id = uuid4()
    bot_id = uuid4()

    async def fake_execute(statement: object, *_args: object, **_kwargs: object) -> _ScalarResult:
        sql = str(statement)
        if "has_table_privilege" in sql:
            return _ScalarResult(True)
        if "bot_runtime_state" in sql:
            return _ScalarResult(("READY", "OK", heartbeat))
        if "bot_runtime_lease" in sql:
            return _ScalarResult(None)
        if "bot_decision" in sql:
            return _ScalarResult(decision_ts)
        raise AssertionError(f"Unexpected SQL: {sql}")

    session = SimpleNamespace(
        bind=SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
        execute=AsyncMock(side_effect=fake_execute),
    )
    repo = BotOperationsRepository(session)  # type: ignore[arg-type]
    monkeypatch.setattr(
        "trading_bot.adapters.database.repositories.bot_operations.BotRuntimeControlRepository.current_bot",
        AsyncMock(return_value=None),
    )

    runtime = await repo.bot_runtime(workspace_id, bot_id)
    assert runtime.last_tick_at == decision_ts
