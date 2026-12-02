"""Unit tests cho CRY-491 (WP-04F/Review4): Projection DB đồng bộ legacy CRY-274."""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from uuid import UUID, uuid4

import pytest

from trading_bot.adapters.database.models import OutboxEvent, Workspace
from trading_bot.application.operational_alert_outbox import list_operational_alerts

ROOT = Path(__file__).resolve().parents[2]
MIGRATION_PATH = ROOT / "migrations/versions/p9d0e1f2a3b4_wp04f_legacy_alert_delivery_projection.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("p9d0e1f2a3b4_mig", MIGRATION_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_p9d0e1f2a3b4_acl_and_scope_contracts() -> None:
    mod = _load_migration()
    assert mod.revision == "p9d0e1f2a3b4"
    assert mod.down_revision == "o8c9d0e1f2a3"
    assert len(mod._ALLOWLIST_EVENTS) == 28

    src = MIGRATION_PATH.read_text(encoding="utf-8")
    assert "SECURITY DEFINER" in src
    assert "wp04f_is_active_owner(target_workspace, current_mem)" in src
    assert "target_workspace IS DISTINCT FROM current_ws" in src
    assert "REVOKE ALL ON FUNCTION public.{FN_NAME}(uuid, uuid[]) FROM PUBLIC" in src
    assert "GRANT EXECUTE ON FUNCTION public.{FN_NAME}(uuid, uuid[]) TO {ADMIN}" in src
    assert "GRANT SELECT" not in src
    assert "MULTIPLE_DELIVERY_ERRORS" in src
    assert "def downgrade()" in src


@pytest.mark.asyncio
async def test_list_operational_alerts_merges_postgres_delivery_projection() -> None:
    ws_id = uuid4()
    ev_ledger_id = uuid4()
    ev_legacy_id = uuid4()
    now = datetime(2026, 12, 2, 14, 0, tzinfo=UTC)

    ev_ledger = OutboxEvent(
        id=ev_ledger_id,
        workspace_id=ws_id,
        event_type="bot.paused",
        aggregate_type="bot_instance",
        aggregate_id=uuid4(),
        occurred_at=now,
        created_at=now,
        correlation_id=uuid4(),
        idempotency_key="cry491-ledger",
        schema_version=1,
        payload={"reason": "Pause ledger"},
        status="DEAD",
        attempts=0,
    )
    ev_legacy = OutboxEvent(
        id=ev_legacy_id,
        workspace_id=ws_id,
        event_type="ops.circuit_breaker.tripped",
        aggregate_type="circuit_breaker",
        aggregate_id=uuid4(),
        occurred_at=now,
        created_at=now,
        correlation_id=uuid4(),
        idempotency_key="cry491-legacy",
        schema_version=1,
        payload={"reason": "Legacy circuit"},
        status="DEAD",
        attempts=3,
        last_error_code="LegacyTimeout",
    )

    class _FakeScalarResult:
        def __init__(self, items: list[OutboxEvent]) -> None:
            self._items = items

        def all(self) -> list[OutboxEvent]:
            return self._items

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

    class _FakePgSession:
        bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        async def execute(
            self, stmt: object, params: dict[str, object] | None = None
        ) -> _FakeExecResult:
            sql = str(stmt)
            if "FROM workspace" in sql:
                return _FakeExecResult(row=SimpleNamespace(name="WS 491", mode="PAPER"))
            if "wp04f_legacy_operational_alerts" in sql:
                return _FakeExecResult(
                    rows=[
                        {
                            "event_id": ev_ledger_id,
                            "event_type": "bot.paused",
                            "mode": "PAPER",
                            "bot_id": None,
                            "reason": "Pause ledger",
                            "status": "DEAD",
                            "attempts": 0,
                            "last_error_code": None,
                            "created_at": now,
                            "available_at": now,
                            "completed_at": now,
                        },
                        {
                            "event_id": ev_legacy_id,
                            "event_type": "ops.circuit_breaker.tripped",
                            "mode": "PAPER",
                            "bot_id": None,
                            "reason": "Legacy circuit",
                            "status": "DEAD",
                            "attempts": 3,
                            "last_error_code": "LegacyTimeout",
                            "created_at": now,
                            "available_at": now,
                            "completed_at": now,
                        },
                    ]
                )
            if "wp04f_project_legacy_alert_delivery" in sql:
                assert params is not None
                assert params["ws"] == ws_id
                return _FakeExecResult(
                    rows=[
                        SimpleNamespace(
                            outbox_event_id=ev_ledger_id,
                            has_manifest=True,
                            total_attempts=4,
                            last_error_code="MULTIPLE_DELIVERY_ERRORS",
                        ),
                        SimpleNamespace(
                            outbox_event_id=ev_legacy_id,
                            has_manifest=False,
                            total_attempts=3,
                            last_error_code="LegacyTimeout",
                        ),
                    ]
                )
            return _FakeExecResult()

        async def scalars(self, _stmt: object) -> _FakeScalarResult:
            return _FakeScalarResult([ev_ledger, ev_legacy])

    alerts = await list_operational_alerts(
        _FakePgSession(),  # type: ignore[arg-type]
        workspace_id=ws_id,
        include_delivered=True,
    )
    by_id: dict[UUID, object] = {a.event_id: a for a in alerts}
    assert by_id[ev_ledger_id].attempts == 4  # type: ignore[attr-defined]
    assert by_id[ev_ledger_id].last_error_code == "MULTIPLE_DELIVERY_ERRORS"  # type: ignore[attr-defined]
    assert by_id[ev_legacy_id].attempts == 3  # type: ignore[attr-defined]
    assert by_id[ev_legacy_id].last_error_code == "LegacyTimeout"  # type: ignore[attr-defined]
    # Keep Workspace import used for clarity
    assert Workspace.__tablename__ == "workspace"
