"""Kiểm thử trang lịch sử/chi tiết notification và URL HTTPS workspace-scoped."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from trading_bot.admin import owner_notifications_router as notification_pages
from trading_bot.admin.session_redirect import login_url
from trading_bot.app import create_app
from trading_bot.application.owner_notification_links import build_owner_notification_url
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.router import current_identity
from trading_bot.auth.service import AuthIdentity
from trading_bot.config.settings import AppSettings

WORKSPACE = UUID("9b2299f1-a58e-45c7-b0ad-83feb0862510")
MEMBERSHIP = UUID("a93c4b18-f76c-4cfb-9bad-9e0aee5ccadc")
USER = UUID("d33fa90f-697d-43bd-8b8f-0a89f3e97f57")
EVENT = UUID("4b17e9f1-2d77-44a7-a9cf-d372f547e573")


class _UnitOfWork:
    def __init__(self, *_args: object, **_kwargs: object) -> None:
        self.session = object()

    async def __aenter__(self) -> _UnitOfWork:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None


def _identity(role: Role = Role.OWNER) -> AuthIdentity:
    return AuthIdentity(
        principal=Principal(
            workspace_id=WORKSPACE,
            membership_id=MEMBERSHIP,
            user_id=USER,
            roles=frozenset({role}),
            mfa_verified_at=datetime.now(UTC),
            mfa_method=MfaMethod.TOTP,
        ),
        email="owner@example.test",
    )


def _client(monkeypatch: pytest.MonkeyPatch, role: Role = Role.OWNER) -> TestClient:
    app = create_app(AppSettings(app_env="test", process_role="admin-web"))
    app.dependency_overrides[current_identity] = lambda: _identity(role)
    app.state.session_factory = object()
    monkeypatch.setattr(notification_pages, "UnitOfWork", _UnitOfWork)
    return TestClient(app)


def _notification() -> dict[str, object]:
    return {
        "event_id": str(EVENT),
        "event_type": "approval.approved",
        "category": "approval",
        "title_vi": "Đã phê duyệt thay đổi",
        "aggregate_type": "approval_request",
        "aggregate_id": str(EVENT),
        "occurred_at": "2026-12-01T08:30:00+00:00",
        "created_at": "2026-12-01T08:30:00+00:00",
        "reason": "Đã ẩn bí mật trong nội dung",
        "action": "publish",
        "status": "APPROVED",
        "environment": "PAPER",
        "subject_type": "strategy_release",
        "delivery_status": "SENT",
        "delivery_attempts": 1,
        "delivery_completed_at": "2026-12-01T08:30:02+00:00",
    }


def test_notification_url_requires_https_and_a_configured_host() -> None:
    expected = f"https://admin.example.test/admin/notifications/{EVENT}"

    assert (
        build_owner_notification_url(
            EVENT,
            admin_base_url="https://admin.example.test/",
            allowed_hosts=("admin.example.test",),
        )
        == expected
    )
    assert (
        build_owner_notification_url(
            EVENT,
            admin_base_url="http://admin.example.test",
            allowed_hosts=("admin.example.test",),
        )
        is None
    )
    assert (
        build_owner_notification_url(
            EVENT,
            admin_base_url="https://evil.example.test",
            allowed_hosts=("admin.example.test",),
        )
        is None
    )
    assert (
        build_owner_notification_url(
            EVENT,
            admin_base_url="https://admin.example.test/prefix",
            allowed_hosts=("admin.example.test",),
        )
        is None
    )
    assert (
        build_owner_notification_url(
            EVENT,
            admin_base_url="https://admin.example.test:8443",
            allowed_hosts=("admin.example.test",),
        )
        is None
    )
    assert (
        build_owner_notification_url(
            EVENT,
            admin_base_url="https://admin.example.test",
            allowed_hosts=(),
        )
        is None
    )


def test_login_next_keeps_the_exact_notification_detail_path() -> None:
    target = f"/admin/notifications/{EVENT}?category=approval"

    assert login_url(target) == (
        f"/admin/login?next=%2Fadmin%2Fnotifications%2F{EVENT}%3Fcategory%3Dapproval"
    )
    assert login_url("https://evil.example.test/admin/notifications") == "/admin/login"


def test_owner_history_page_uses_identity_scope_and_preserves_filter_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    async def list_stub(_session: object, **kwargs: object) -> dict[str, object]:
        calls.append(kwargs)
        return {"items": [_notification()], "next_cursor": "cursor-next"}

    monkeypatch.setattr(notification_pages, "list_owner_notifications", list_stub)
    client = _client(monkeypatch)

    response = client.get(
        "/admin/notifications?category=approval&delivery_status=SENT&workspace_id="
        "22222222-2222-4222-8222-222222222222"
    )

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert calls == [
        {
            "workspace_id": WORKSPACE,
            "membership_id": MEMBERSHIP,
            "cursor": None,
            "limit": 20,
            "category": "approval",
            "delivery_status": "SENT",
        }
    ]
    assert "Đã phê duyệt thay đổi" in response.text
    assert "Đã ẩn bí mật trong nội dung" in response.text
    assert "cursor-next" in response.text
    assert "delivery_status=SENT" in response.text
    assert "telegram_chat_id" not in response.text
    assert "raw_diff" not in response.text


def test_notification_pages_are_owner_only_and_no_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        notification_pages,
        "list_owner_notifications",
        lambda *_args, **_kwargs: pytest.fail("route phải chặn trước khi truy vấn"),
    )
    client = _client(monkeypatch, Role.OPERATOR)

    response = client.get("/admin/notifications")

    assert response.status_code == 403
    assert response.headers["cache-control"] == "no-store"


def test_notification_detail_returns_uniform_404_for_missing_or_cross_workspace_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def get_stub(_session: object, **kwargs: object) -> None:
        assert kwargs["workspace_id"] == WORKSPACE
        assert kwargs["membership_id"] == MEMBERSHIP
        return None

    monkeypatch.setattr(notification_pages, "get_owner_notification", get_stub)
    client = _client(monkeypatch)

    response = client.get(f"/admin/notifications/{EVENT}")

    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-store"
    assert "workspace hiện tại" in response.text


def test_notification_detail_renders_sanitized_event_and_current_owner_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def get_stub(_session: object, **kwargs: object) -> dict[str, object]:
        assert kwargs["workspace_id"] == WORKSPACE
        assert kwargs["membership_id"] == MEMBERSHIP
        assert kwargs["event_id"] == EVENT
        return _notification()

    monkeypatch.setattr(notification_pages, "get_owner_notification", get_stub)
    client = _client(monkeypatch)

    response = client.get(f"/admin/notifications/{EVENT}")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert "Đã phê duyệt thay đổi" in response.text
    assert "Đã ẩn bí mật trong nội dung" in response.text
    assert "Gửi thành công" in response.text
    assert "telegram_chat_id" not in response.text
    assert "telegram_user_id" not in response.text
    assert "raw_diff" not in response.text


def test_telegram_settings_page_explains_workspace_scope_and_links_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trading_bot.admin import web_router

    class _Bindings:
        async def list_bindings(self, _principal: object) -> list[object]:
            return []

    class _Auth:
        async def issue_csrf_token(self, _cookie: str | None) -> str:
            return "csrf-test"

    client = _client(monkeypatch)
    client.app.state.telegram_binding_service = _Bindings()
    client.app.state.auth_service = _Auth()
    monkeypatch.setattr(
        web_router,
        "read_session_cookie",
        lambda _request: "session-test",
    )

    response = client.get("/admin/telegram")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert 'href="/admin/notifications"' in response.text
    assert "Mọi Owner có Telegram đã liên kết nhận sự kiện của workspace này" in response.text


def test_history_page_shows_safe_recovery_message_when_store_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy.exc import SQLAlchemyError

    async def unavailable(_session: object, **_kwargs: object) -> dict[str, object]:
        raise SQLAlchemyError("secret database connection string")

    monkeypatch.setattr(notification_pages, "list_owner_notifications", unavailable)
    client = _client(monkeypatch)

    response = client.get("/admin/notifications")

    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert "Tạm thời chưa thể tải lịch sử thông báo" in response.text
    assert "secret database connection string" not in response.text
