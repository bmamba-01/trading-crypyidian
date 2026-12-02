"""Unit test cho WP-04F Task 5 (CRY-483): Owner-only notification API & serializer."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

from trading_bot.adapters.database.models import OutboxEvent, OwnerNotificationDelivery
from trading_bot.admin.owner_notifications_router import (
    _OWNER_READ_POLICY,
)
from trading_bot.admin.owner_notifications_router import (
    router as owner_notifications_router,
)
from trading_bot.application.owner_notifications import (
    OwnerNotificationItem,
    OwnerNotificationPage,
    _extract_summary_fields,
    _serialize_item,
    category_for_event_type,
    list_owner_notifications,
)
from trading_bot.auth.policy import Principal, Role
from trading_bot.auth.router import current_identity
from trading_bot.auth.service import AuthIdentity


def _identity(
    role: Role, *, workspace_id: UUID | None = None, membership_id: UUID | None = None
) -> AuthIdentity:
    ws_id = workspace_id or uuid4()
    mem_id = membership_id or uuid4()
    principal = Principal(
        user_id=uuid4(),
        membership_id=mem_id,
        workspace_id=ws_id,
        roles=frozenset({role}),
        mfa_verified_at=datetime.now(UTC),
    )
    return AuthIdentity(principal=principal, email="user@test.local")


class _DummyUow:
    def __init__(self, sessions: object, **kwargs: object) -> None:
        del sessions, kwargs
        self.session = object()

    async def __aenter__(self) -> _DummyUow:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None


def _build_app(identity_obj: AuthIdentity) -> FastAPI:
    app = FastAPI()
    app.include_router(owner_notifications_router)
    app.state.session_factory = object()
    app.dependency_overrides[current_identity] = lambda: identity_obj
    if _OWNER_READ_POLICY.dependency is not None:
        app.dependency_overrides[_OWNER_READ_POLICY.dependency] = lambda: identity_obj
    return app


def test_category_mapping_and_summary_allowlist_strips_sensitive_fields() -> None:
    assert category_for_event_type("bot.paused") == "runtime"
    assert category_for_event_type("settings.published") == "settings"
    assert category_for_event_type("risk_appetite.published") == "risk"
    assert category_for_event_type("strategy_release.published") == "strategy"
    assert category_for_event_type("approval.requested") == "approval"

    summary = _extract_summary_fields(
        {
            "action": "settings.publish",
            "environment": "LIVE",
            "chat_id": 99999,
            "telegram_user_id": "88888",
            "payload_hash": "deadbeef",
            "raw_diff": {"a": 1},
            "balance": "10000",
        }
    )
    assert summary == {"action": "settings.publish", "environment": "LIVE"}

    ev = OutboxEvent(
        id=uuid4(),
        workspace_id=uuid4(),
        event_type="approval.cancelled",
        aggregate_type="approval_request",
        aggregate_id=uuid4(),
        occurred_at=datetime(2026, 12, 2, 2, 0, tzinfo=UTC),
        created_at=datetime(2026, 12, 2, 2, 0, tzinfo=UTC),
        correlation_id=uuid4(),
        idempotency_key="k1",
        schema_version=1,
        payload={
            "mode": "LIVE",
            "reason": "Hủy api_key=SECRET_VAL",
            "chat_id": "77777",
            "payload_hash": "abcd",
        },
        status="PENDING",
        attempts=0,
    )
    delivery = OwnerNotificationDelivery(
        id=uuid4(),
        workspace_id=ev.workspace_id,
        manifest_id=uuid4(),
        outbox_event_id=ev.id,
        telegram_binding_id=uuid4(),
        membership_id=uuid4(),
        state="SENT",
        attempts=1,
        available_at=datetime(2026, 12, 2, 2, 0, tzinfo=UTC),
    )
    item = _serialize_item(
        ev,
        delivery,
        mode="PAPER",
        workspace_label="WS Test",
        admin_base_url="https://admin.local",
    )
    dumped = item.to_dict()
    assert dumped["delivery_mode"] == "HISTORY_ONLY"
    assert dumped["delivery_status"] == "SENT"
    assert "chat_id" not in str(dumped)
    assert "77777" not in str(dumped)
    assert "SECRET_VAL" not in str(dumped)
    assert "payload_hash" not in str(dumped)


@pytest.mark.parametrize("role", [Role.OPERATOR, Role.RISK_ADMIN, Role.STRATEGY_ADMIN])
def test_non_owner_rejected_with_403(role: Role) -> None:
    app = _build_app(_identity(role))
    client = TestClient(app)
    r1 = client.get("/api/v1/owner-notifications")
    r2 = client.get(f"/api/v1/owner-notifications/{uuid4()}")
    assert r1.status_code == 403
    assert r2.status_code == 403


def test_api_list_limit_bounds_no_store_and_identity_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    ws_id = uuid4()
    mem_id = uuid4()
    ident = _identity(Role.OWNER, workspace_id=ws_id, membership_id=mem_id)
    app = _build_app(ident)
    monkeypatch.setattr("trading_bot.admin.owner_notifications_router.UnitOfWork", _DummyUow)

    captured_calls: list[dict[str, object]] = []

    async def _fake_list(session: object, **kwargs: object) -> OwnerNotificationPage:
        del session
        captured_calls.append(kwargs)
        return OwnerNotificationPage(
            items=(
                OwnerNotificationItem(
                    event_id=uuid4(),
                    event_type="bot.paused",
                    category="runtime",
                    title_vi="Tạm dừng bot",
                    mode="PAPER",
                    reason="Test",
                    admin_link="/admin/bots/1",
                    aggregate_type="bot_instance",
                    aggregate_id=uuid4(),
                    occurred_at=datetime(2026, 12, 2, 2, 0, tzinfo=UTC),
                    created_at=datetime(2026, 12, 2, 2, 0, tzinfo=UTC),
                    delivery_mode="TELEGRAM_PUSH",
                    delivery_status="SENT",
                    delivery_attempts=1,
                    delivery_last_error_code=None,
                    delivery_completed_at=datetime(2026, 12, 2, 2, 1, tzinfo=UTC),
                    summary_fields={},
                ),
            ),
            next_cursor="abc",
        )

    monkeypatch.setattr(
        "trading_bot.admin.owner_notifications_router.list_owner_notifications",
        _fake_list,
    )
    monkeypatch.setattr(
        "trading_bot.admin.owner_notifications_router.get_owner_notification",
        AsyncMock(return_value=None),
    )

    client = TestClient(app)
    # Client cố truyền workspace_id giả qua query -> vẫn dùng ws_id từ current_identity
    resp = client.get(f"/api/v1/owner-notifications?workspace_id={uuid4()}")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    assert captured_calls[0]["limit"] == 20
    assert captured_calls[0]["workspace_id"] == ws_id
    assert captured_calls[0]["membership_id"] == mem_id

    assert client.get("/api/v1/owner-notifications?limit=101").status_code == 422
    assert client.get("/api/v1/owner-notifications?limit=0").status_code == 422

    # 404 đồng nhất cho missing/cross-workspace
    missing_resp = client.get(f"/api/v1/owner-notifications/{uuid4()}")
    assert missing_resp.status_code == 404
    assert missing_resp.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_list_owner_notifications_cursor_pagination_and_validation() -> None:
    ws_id = uuid4()
    mem_id = uuid4()
    t0 = datetime(2026, 12, 2, 2, 0, tzinfo=UTC)
    ev1 = OutboxEvent(
        id=uuid4(),
        workspace_id=ws_id,
        event_type="bot.paused",
        aggregate_type="bot_instance",
        aggregate_id=uuid4(),
        occurred_at=t0,
        created_at=t0,
        correlation_id=uuid4(),
        idempotency_key="k1",
        schema_version=1,
        payload={"reason": "R1"},
        status="DELIVERED",
        attempts=1,
    )
    ev2 = OutboxEvent(
        id=uuid4(),
        workspace_id=ws_id,
        event_type="bot.resumed",
        aggregate_type="bot_instance",
        aggregate_id=uuid4(),
        occurred_at=t0 - timedelta(seconds=1),
        created_at=t0 - timedelta(seconds=1),
        correlation_id=uuid4(),
        idempotency_key="k2",
        schema_version=1,
        payload={"reason": "R2"},
        status="DELIVERED",
        attempts=1,
    )

    session = AsyncMock()
    projected_rows = [
        {
            "event_id": ev1.id,
            "event_type": ev1.event_type,
            "aggregate_type": ev1.aggregate_type,
            "aggregate_id": ev1.aggregate_id,
            "occurred_at": ev1.occurred_at,
            "created_at": ev1.created_at,
            "payload": ev1.payload,
            "delivery_state": None,
            "delivery_attempts": None,
            "delivery_completed_at": None,
            "delivery_last_error_code": None,
        },
        {
            "event_id": ev2.id,
            "event_type": ev2.event_type,
            "aggregate_type": ev2.aggregate_type,
            "aggregate_id": ev2.aggregate_id,
            "occurred_at": ev2.occurred_at,
            "created_at": ev2.created_at,
            "payload": ev2.payload,
            "delivery_state": None,
            "delivery_attempts": None,
            "delivery_completed_at": None,
            "delivery_last_error_code": None,
        },
    ]
    session.execute.side_effect = [
        SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: projected_rows)),
        SimpleNamespace(one_or_none=lambda: ("WS A", "PAPER")),
    ]

    page = await list_owner_notifications(
        session,
        workspace_id=ws_id,
        membership_id=mem_id,
        limit=1,
    )
    assert len(page.items) == 1
    assert page.items[0].event_id == ev1.id
    assert page.next_cursor is not None
    sql = str(session.execute.call_args_list[0].args[0].compile(dialect=postgresql.dialect()))
    assert "wp04f_owner_notification_event_projection" in sql
    assert "wp04f_owner_notification_delivery_status" in sql
    assert "outbox_event.payload" not in sql
    assert "owner_notification_delivery.membership_id" not in sql

    with pytest.raises(ValueError, match="Cursor"):
        await list_owner_notifications(
            session, workspace_id=ws_id, membership_id=mem_id, cursor="not-valid-cursor"
        )
    with pytest.raises(ValueError, match="Danh mục"):
        await list_owner_notifications(
            session, workspace_id=ws_id, membership_id=mem_id, category="invalid"
        )
