"""Unit tests cho CRY-492 (WP-04F/Review5): Thu hẹp quyền Admin Web đọc delivery ledger."""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from uuid import uuid4

import pytest

from trading_bot.application.owner_notifications import (
    get_owner_notification,
    list_owner_notifications,
)

ROOT = Path(__file__).resolve().parents[2]
MIGRATION_PATH = ROOT / "migrations/versions/q0e1f2a3b4c5_wp04f_owner_delivery_projection.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("q0e1f2a3b4c5_mig", MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_q0e1f2a3b4c5_revokes_delivery_select_and_grants_projection() -> None:
    mod = _load_migration()
    assert mod.revision == "q0e1f2a3b4c5"
    assert mod.down_revision == "p9d0e1f2a3b4"

    src = MIGRATION_PATH.read_text(encoding="utf-8")
    assert "SECURITY DEFINER" in src
    assert "target_workspace IS DISTINCT FROM current_ws" in src
    assert "target_membership IS DISTINCT FROM current_mem" in src
    assert "public.wp04f_is_active_owner(target_workspace, target_membership)" in src
    assert "REVOKE SELECT ON TABLE public.{DELIVERY_TABLE} FROM {ADMIN}" in src
    assert "GRANT EXECUTE ON FUNCTION public.{FN_NAME}(uuid, uuid, uuid[]) TO {ADMIN}" in src
    sql_body = src.split("def upgrade()", 1)[1]
    assert "telegram_binding_id" not in sql_body
    assert "manifest_id" not in sql_body
    assert "lease_owner" not in sql_body


@pytest.mark.asyncio
async def test_owner_notifications_queries_projection_on_postgres_without_delivery_join() -> None:
    ws_id = uuid4()
    mem_id = uuid4()
    ev_id = uuid4()
    now = datetime(2026, 12, 2, 17, 0, tzinfo=UTC)
    seen_sqls: list[str] = []

    class _FakeExecResult:
        def __init__(self, row: object = None, rows: list[object] | None = None) -> None:
            self._row = row
            self._rows = rows or []

        def one_or_none(self) -> object:
            return self._row

        def all(self) -> list[object]:
            return self._rows

        def mappings(self) -> _FakeExecResult:
            return self

        def first(self) -> object | None:
            return self._rows[0] if self._rows else None

    class _FakePgSession:
        bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        async def execute(
            self, stmt: object, params: dict[str, object] | None = None
        ) -> _FakeExecResult:
            del params
            sql = str(stmt)
            seen_sqls.append(sql)
            if "FROM workspace" in sql:
                return _FakeExecResult(row=("WS 492", "PAPER"))
            if "FROM outbox_event" in sql:
                event_row = {
                    "event_id": ev_id,
                    "event_type": "bot.paused",
                    "aggregate_type": "bot_instance",
                    "aggregate_id": uuid4(),
                    "occurred_at": now,
                    "created_at": now,
                    "payload": {"reason": "Test 492"},
                    "delivery_state": "DELIVERED",
                    "delivery_attempts": 1,
                    "delivery_completed_at": now,
                    "delivery_last_error_code": None,
                }
                return _FakeExecResult(row=event_row, rows=[event_row])
            if "wp04f_project_owner_deliveries" in sql:
                proj_row = SimpleNamespace(
                    outbox_event_id=ev_id,
                    delivery_status="SENT",
                    delivery_attempts=2,
                    delivery_last_error_code=None,
                    delivery_completed_at=now,
                )
                return _FakeExecResult(row=proj_row, rows=[proj_row])
            return _FakeExecResult()

    page = await list_owner_notifications(
        _FakePgSession(),  # type: ignore[arg-type]
        workspace_id=ws_id,
        membership_id=mem_id,
        delivery_status="SENT",
    )
    assert len(page.items) == 1
    assert page.items[0].delivery_status == "SENT"
    assert page.items[0].delivery_attempts == 2
    assert any("wp04f_project_owner_deliveries" in sql for sql in seen_sqls)
    assert all("FROM owner_notification_delivery" not in sql for sql in seen_sqls)
    assert all("JOIN owner_notification_delivery" not in sql for sql in seen_sqls)

    seen_sqls.clear()
    detail = await get_owner_notification(
        _FakePgSession(),  # type: ignore[arg-type]
        workspace_id=ws_id,
        membership_id=mem_id,
        event_id=ev_id,
    )
    assert detail is not None
    assert detail.delivery_status == "SENT"
    assert any("wp04f_project_owner_deliveries" in sql for sql in seen_sqls)
    assert all("FROM owner_notification_delivery" not in sql for sql in seen_sqls)
    assert all("JOIN owner_notification_delivery" not in sql for sql in seen_sqls)
