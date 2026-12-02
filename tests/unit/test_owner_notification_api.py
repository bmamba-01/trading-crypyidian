"""Kiểm thử API Owner-only và serializer an toàn của WP-04F Task5."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

from trading_bot.app import create_app
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.router import current_identity
from trading_bot.auth.service import AuthIdentity
from trading_bot.config.settings import AppSettings

WORKSPACE_A = UUID("c91cd155-e2ba-4a2e-9893-ea357bd47ac0")
MEMBERSHIP_A = UUID("f91f8564-ab74-42c0-aa25-c1ee8439cf8c")
USER_A = UUID("13a1d9f6-c3b7-4c80-8a45-ff2820f6d1f7")
EVENT_ID = UUID("c52aab06-cbc1-4780-bde7-48d03cb6c53e")


def _identity(*roles: Role) -> AuthIdentity:
    return AuthIdentity(
        principal=Principal(
            user_id=USER_A,
            membership_id=MEMBERSHIP_A,
            workspace_id=WORKSPACE_A,
            roles=frozenset(roles),
            mfa_verified_at=datetime.now(UTC),
            mfa_method=MfaMethod.TOTP,
        ),
        email="owner@example.test",
    )


def _client(*roles: Role, session_factory=None) -> TestClient:
    app = create_app(AppSettings(app_env="test", process_role="admin-web"))
    app.dependency_overrides[current_identity] = lambda: _identity(*roles)
    if session_factory is not None:
        app.state.session_factory = session_factory
    return TestClient(app)


def test_owner_notification_routes_are_owner_only() -> None:
    """Operator không thể dùng endpoint Owner-only dù đã đăng nhập."""
    with _client(Role.OPERATOR) as client:
        response = client.get("/api/v1/owner-notifications")

    assert response.status_code == 403
    assert response.headers["cache-control"] == "no-store"


def test_notification_api_rejects_page_sizes_outside_one_to_one_hundred() -> None:
    """Giới hạn page size được xác thực ở biên API."""
    with _client(Role.OWNER) as client:
        too_small = client.get("/api/v1/owner-notifications?limit=0")
        too_large = client.get("/api/v1/owner-notifications?limit=101")

    assert too_small.status_code == 422
    assert too_large.status_code == 422


def test_notification_detail_missing_event_has_uniform_private_404(monkeypatch) -> None:
    """Event không có trong workspace trả lỗi không tiết lộ sự tồn tại."""
    session = _Session([])
    from trading_bot.admin import owner_notifications_router

    monkeypatch.setattr(
        owner_notifications_router, "_get_sessions", lambda _request: lambda: session
    )
    with _client(Role.OWNER) as client:
        response = client.get(f"/api/v1/owner-notifications/{EVENT_ID}")

    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-store"


def test_notification_serializer_redacts_secrets_and_drops_raw_payload() -> None:
    """Response chỉ chứa field allowlist, không lộ payload hoặc chat ID."""
    from trading_bot.application.owner_notifications import serialize_owner_notification

    now = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    row = SimpleNamespace(
        event_id=EVENT_ID,
        event_type="approval.requested",
        aggregate_type="approval_request",
        aggregate_id=UUID("721b4b0e-6f21-44d2-84b7-c62fc6099685"),
        occurred_at=now,
        created_at=now,
        payload={
            "reason": "owner request; bot_token=123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef",
            "status": "PENDING",
            "action": "publish_strategy",
            "telegram_chat_id": "987654321",
            "access_token": "must-not-escape",
        },
        delivery_state="SENT",
        delivery_attempts=1,
        delivery_completed_at=now,
    )

    item = serialize_owner_notification(row)

    assert item["event_id"] == str(EVENT_ID)
    assert item["delivery_status"] == "SENT"
    assert "[ĐÃ ẨN BÍ MẬT]" in item["reason"]
    assert "payload" not in item
    assert "telegram_chat_id" not in item
    assert "987654321" not in str(item)
    assert "must-not-escape" not in str(item)


def test_history_only_approval_event_is_marked_not_sent() -> None:
    """Approval canceled/expired được nêu rõ là không gửi Telegram."""
    from trading_bot.application.owner_notifications import serialize_owner_notification

    now = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    row = SimpleNamespace(
        event_id=EVENT_ID,
        event_type="approval.expired",
        aggregate_type="approval_request",
        aggregate_id=EVENT_ID,
        occurred_at=now,
        created_at=now,
        payload={"status": "EXPIRED", "reason": "Hết hạn"},
        delivery_state=None,
        delivery_attempts=None,
        delivery_completed_at=None,
    )

    item = serialize_owner_notification(row)

    assert item["delivery_status"] == "NOT_SENT"


class _Rows:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self._rows = rows

    def mappings(self) -> _Rows:
        return self

    def all(self) -> list[dict[str, object]]:
        return self._rows

    def first(self) -> dict[str, object] | None:
        return self._rows[0] if self._rows else None


class _Session:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self.rows = rows
        self.statements = []
        self.info = {}

    async def begin(self) -> None:
        return None

    async def execute(self, statement, _parameters=None):
        self.statements.append(statement)
        if not hasattr(statement, "compile"):
            return _Rows([])
        return _Rows(self.rows)

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

    async def close(self) -> None:
        return None


def _row(*, event_type: str = "approval.requested") -> dict[str, object]:
    now = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    return {
        "event_id": EVENT_ID,
        "event_type": event_type,
        "aggregate_type": "approval_request",
        "aggregate_id": EVENT_ID,
        "occurred_at": now,
        "created_at": now,
        "payload": {"reason": "Yêu cầu xem xét", "status": "PENDING"},
        "delivery_state": "SENT",
        "delivery_attempts": 1,
        "delivery_completed_at": now,
    }


@pytest.mark.asyncio
async def test_notification_list_defaults_to_twenty_and_binds_workspace_and_membership() -> None:
    """Truy vấn luôn giới hạn workspace/membership theo identity và lấy 21 hàng để phân trang."""
    from trading_bot.application.owner_notifications import list_owner_notifications

    session = _Session([_row()])

    page = await list_owner_notifications(
        session,
        workspace_id=WORKSPACE_A,
        membership_id=MEMBERSHIP_A,
    )

    compiled = session.statements[0].compile(dialect=postgresql.dialect())
    assert compiled.params["workspace_id_1"] == WORKSPACE_A
    assert MEMBERSHIP_A in compiled.params.values()
    assert session.statements[0]._limit_clause.value == 21
    assert len(page["items"]) == 1
    assert page["next_cursor"] is None


@pytest.mark.asyncio
async def test_notification_list_applies_category_delivery_filter_and_cursor() -> None:
    """Filter nhóm/trạng thái và cursor áp dụng trong SQL trước khi giới hạn trang."""
    from trading_bot.application.owner_notifications import (
        encode_notification_cursor,
        list_owner_notifications,
    )

    created_at = datetime(2026, 11, 30, 8, 0, tzinfo=UTC)
    cursor = encode_notification_cursor(created_at, EVENT_ID)
    session = _Session([_row()])

    await list_owner_notifications(
        session,
        workspace_id=WORKSPACE_A,
        membership_id=MEMBERSHIP_A,
        cursor=cursor,
        limit=7,
        category="approval",
        delivery_status="SENT",
    )

    statement = session.statements[0]
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert "outbox_event.created_at <" in sql
    assert "wp04f_owner_notification_event_projection" in sql
    assert "outbox_event.payload" not in sql
    assert "wp04f_owner_notification_delivery_status" in sql
    assert "LEFT OUTER JOIN LATERAL" in sql
    assert "owner_notification_delivery.membership_id" not in sql
    assert "owner_notification_delivery.telegram_binding_id" not in sql
    assert statement._limit_clause.value == 8
    params = statement.compile(dialect=postgresql.dialect()).params
    assert any(
        "approval.requested" in value
        for value in params.values()
        if isinstance(value, (list, tuple))
    )
    assert "SENT" in params.values()


@pytest.mark.asyncio
async def test_notification_detail_query_is_scoped_to_workspace_and_current_owner() -> None:
    """Detail truy vấn event và trạng thái delivery cho đúng membership hiện tại."""
    from trading_bot.application.owner_notifications import get_owner_notification

    session = _Session([_row()])

    result = await get_owner_notification(
        session,
        workspace_id=WORKSPACE_A,
        membership_id=MEMBERSHIP_A,
        event_id=EVENT_ID,
    )

    params = session.statements[0].compile(dialect=postgresql.dialect()).params
    assert WORKSPACE_A in params.values()
    assert MEMBERSHIP_A in params.values()
    assert EVENT_ID in params.values()
    assert result is not None
    assert result["delivery_status"] == "SENT"
