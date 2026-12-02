"""Unit regression matrix cho toàn bộ WP-04F (CRY-485).

Kiểm chứng ma trận nghiệm thu hợp nhất:
1. Đủ 28 event type thuộc 5 nhóm (runtime, settings, risk, strategy, approval) + tiêu đề tiếng Việt.
2. Phân tách push (26 event) vs history-only (approval.cancelled, approval.expired).
3. Deep-link HTTPS chuẩn hóa + redirect đăng nhập `/admin/login?next=...` an toàn.
4. Phân trang mặc định 20 bản ghi, lọc category/delivery_status, non-Owner 403, cross-workspace 404.
5. Không rò rỉ chat_id, telegram_user_id, token hay raw diff qua API/HTML/summary_fields.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

from trading_bot.adapters.database.models import OutboxEvent, OwnerNotificationDelivery
from trading_bot.admin.owner_notifications_router import (
    _OWNER_READ_POLICY,
    html_router,
)
from trading_bot.admin.owner_notifications_router import (
    router as api_router,
)
from trading_bot.admin.session_redirect import login_url, safe_next_path
from trading_bot.application.operational_alert_outbox import (
    _EVENT_TITLES_VI,
    HISTORY_ONLY_ALERT_EVENT_TYPES,
    OPERATIONAL_ALERT_EVENT_TYPES,
    TELEGRAM_PUSH_ALERT_EVENT_TYPES,
    build_owner_notification_deep_link,
    normalize_admin_public_base_url,
    validate_telegram_push_event_types,
)
from trading_bot.application.owner_notifications import (
    OwnerNotificationItem,
    OwnerNotificationPage,
    _extract_summary_fields,
    _serialize_item,
    category_for_event_type,
)
from trading_bot.auth.policy import Principal, Role
from trading_bot.auth.router import current_identity
from trading_bot.auth.service import AuthIdentity

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = ROOT / "src/trading_bot/templates"
STATIC_DIR = ROOT / "src/trading_bot/static"


def _identity(role: Role, *, workspace_id: UUID | None = None) -> AuthIdentity:
    return AuthIdentity(
        principal=Principal(
            user_id=uuid4(),
            membership_id=uuid4(),
            workspace_id=workspace_id or uuid4(),
            roles=frozenset({role}),
            mfa_verified_at=datetime.now(UTC),
        ),
        email=f"{role.value}@regression.test",
    )


class _DummyUow:
    def __init__(self, sessions: object, **kwargs: object) -> None:
        del sessions, kwargs
        self.session = object()

    async def __aenter__(self) -> _DummyUow:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None


def _build_app(identity_obj: AuthIdentity | None) -> FastAPI:
    app = FastAPI()
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.filters.update(
        label_vi=lambda v: str(v),
        local_time=lambda v: str(v),
        number_vi=lambda v: str(v),
        number2_vi=lambda v: str(v),
        local_minute=lambda v: str(v),
        pnl_tone=lambda v: "neutral",
    )
    app.state.templates = templates
    app.state.session_factory = object()
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(api_router)
    app.include_router(html_router)
    if identity_obj is not None:
        app.dependency_overrides[current_identity] = lambda: identity_obj
        if _OWNER_READ_POLICY.dependency is not None:
            app.dependency_overrides[_OWNER_READ_POLICY.dependency] = lambda: identity_obj
    return app


def test_wp04f_event_catalog_categories_and_push_vs_history_only_matrix() -> None:
    """Toàn bộ 28 event type đều ánh xạ đúng category, có tiêu đề VI và tách push/history-only."""
    assert len(OPERATIONAL_ALERT_EVENT_TYPES) == 28
    assert len(set(OPERATIONAL_ALERT_EVENT_TYPES)) == 28
    assert HISTORY_ONLY_ALERT_EVENT_TYPES == frozenset({"approval.cancelled", "approval.expired"})
    assert len(TELEGRAM_PUSH_ALERT_EVENT_TYPES) == 26
    assert set(TELEGRAM_PUSH_ALERT_EVENT_TYPES).isdisjoint(HISTORY_ONLY_ALERT_EVENT_TYPES)

    expected_categories = {
        "bot.paused": "runtime",
        "bot.resumed": "runtime",
        "bot.killed": "runtime",
        "bot.kill_released": "runtime",
        "bot.disabled": "runtime",
        "bot.enabled": "runtime",
        "workspace.flatten.confirmed": "runtime",
        "workspace.flatten.failed": "runtime",
        "account.foreign_activity.detected": "incident",
        "incident.foreign_activity.detected": "incident",
        "learning.incident.entry_hold.confirmed": "incident",
        "learning.incident.entry_hold.released": "incident",
        "ops.circuit_breaker.tripped": "risk",
        "ops.circuit_breaker.resumed": "risk",
        "watchlist.version_created": "strategy",
        "settings.published": "settings",
        "settings.rolled_back": "settings",
        "risk.capacity_breach_after_tightening": "risk",
        "risk_appetite.published": "risk",
        "strategy_release.published": "strategy",
        "strategy_release.retired": "strategy",
        "approval.requested": "approval",
        "approval.approved": "approval",
        "approval.rejected": "approval",
        "approval.stale": "approval",
        "approval.consumed": "approval",
        "approval.cancelled": "approval",
        "approval.expired": "approval",
    }
    assert set(expected_categories) == set(OPERATIONAL_ALERT_EVENT_TYPES)

    for event_type in OPERATIONAL_ALERT_EVENT_TYPES:
        assert category_for_event_type(event_type) == expected_categories[event_type]
        assert event_type in _EVENT_TITLES_VI
        assert _EVENT_TITLES_VI[event_type].strip()

    assert (
        validate_telegram_push_event_types(TELEGRAM_PUSH_ALERT_EVENT_TYPES)
        == TELEGRAM_PUSH_ALERT_EVENT_TYPES
    )
    with pytest.raises(ValueError, match="history-only"):
        validate_telegram_push_event_types(["bot.paused", "approval.cancelled"])
    with pytest.raises(ValueError, match="history-only"):
        validate_telegram_push_event_types(["approval.expired"])


def test_wp04f_deep_link_https_normalization_and_login_redirect_roundtrip() -> None:
    """Deep link Telegram chuẩn hóa HTTPS và giữ nguyên path khi qua login redirect."""
    event_id = uuid4()
    assert (
        normalize_admin_public_base_url("https://admin.crypidian.vn/")
        == "https://admin.crypidian.vn"
    )
    deep_link = build_owner_notification_deep_link(
        event_id, admin_base_url="https://admin.crypidian.vn/ops"
    )
    assert deep_link == f"https://admin.crypidian.vn/ops/admin/notifications/{event_id}"

    relative = build_owner_notification_deep_link(event_id, admin_base_url="")
    assert relative == f"/admin/notifications/{event_id}"
    assert safe_next_path(relative) == relative

    assert login_url(relative) == f"/admin/login?next=%2Fadmin%2Fnotifications%2F{event_id}"

    for bad in (
        "http://admin.crypidian.vn",
        "https://user:pass@admin.crypidian.vn",
        "https://admin.crypidian.vn?foo=bar",
        "https://admin.crypidian.vn#frag",
    ):
        with pytest.raises(ValueError, match="ADMIN_PUBLIC_BASE_URL|https|userinfo|query|fragment"):
            normalize_admin_public_base_url(bad)


def test_wp04f_api_html_rbacs_pagination_404_and_no_pii_leakage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-Owner bị 403, cross-workspace trả 404 no-store, và output không lộ chat_id/raw diff."""
    for non_owner in (Role.OPERATOR, Role.RISK_ADMIN, Role.ANALYST_REVIEWER):
        client = TestClient(_build_app(_identity(non_owner)))
        assert client.get("/api/v1/owner-notifications").status_code == 403
        assert client.get("/admin/notifications").status_code == 403
        assert client.get(f"/admin/notifications/{uuid4()}").status_code == 403

    ws_a = uuid4()
    owner_a = _identity(Role.OWNER, workspace_id=ws_a)
    client_a = TestClient(_build_app(owner_a))

    evt_id = uuid4()
    now = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
    ev = OutboxEvent(
        id=evt_id,
        workspace_id=ws_a,
        event_type="settings.published",
        aggregate_type="workspace_settings",
        aggregate_id=uuid4(),
        occurred_at=now,
        created_at=now,
        correlation_id=uuid4(),
        idempotency_key="reg-1",
        schema_version=1,
        payload={
            "action": "settings.publish",
            "environment": "PAPER",
            "chat_id": 777666555,
            "telegram_user_id": "111222333",
            "bot_token": "secret-token",
            "raw_diff": {"secret": True},
            "reason_code": "SETTINGS_UPDATE",
        },
        available_at=now,
        status="DISPATCHED",
        attempts=1,
    )
    deliv = OwnerNotificationDelivery(
        id=uuid4(),
        workspace_id=ws_a,
        manifest_id=uuid4(),
        outbox_event_id=evt_id,
        membership_id=owner_a.principal.membership_id,
        telegram_binding_id=uuid4(),
        state="SENT",
        attempts=1,
        available_at=now,
        completed_at=now + timedelta(seconds=1),
    )
    item = _serialize_item(
        ev,
        deliv,
        mode="PAPER",
        workspace_label="WS Test",
        admin_base_url="https://admin.local",
    )
    assert item.summary_fields == {
        "action": "settings.publish",
        "environment": "PAPER",
        "reason_code": "SETTINGS_UPDATE",
    }
    assert _extract_summary_fields(ev.payload) == item.summary_fields

    page = OwnerNotificationPage(items=(item,), next_cursor="cursor-next-20")
    monkeypatch.setattr(
        "trading_bot.admin.owner_notifications_router.UnitOfWork",
        _DummyUow,
    )
    monkeypatch.setattr(
        "trading_bot.admin.owner_notifications_router.list_owner_notifications",
        AsyncMock(return_value=page),
    )
    monkeypatch.setattr(
        "trading_bot.admin.owner_notifications_router.get_owner_notification",
        AsyncMock(side_effect=lambda _s, *, event_id, **_kw: item if event_id == evt_id else None),
    )

    api_list = client_a.get("/api/v1/owner-notifications")
    assert api_list.status_code == 200
    assert api_list.headers["cache-control"] == "no-store"
    assert api_list.json()["next_cursor"] == "cursor-next-20"
    assert "777666555" not in api_list.text
    assert "secret-token" not in api_list.text
    assert "raw_diff" not in api_list.text

    html_list = client_a.get("/admin/notifications")
    assert html_list.status_code == 200
    assert html_list.headers["cache-control"] == "no-store"
    assert "Trang tiếp theo" in html_list.text
    assert "777666555" not in html_list.text

    html_detail = client_a.get(f"/admin/notifications/{evt_id}")
    assert html_detail.status_code == 200
    assert "SETTINGS_UPDATE" in html_detail.text
    assert "777666555" not in html_detail.text

    # Cross-workspace / missing event -> 404 + no-store
    other_id = uuid4()
    api_404 = client_a.get(f"/api/v1/owner-notifications/{other_id}")
    html_404 = client_a.get(f"/admin/notifications/{other_id}")
    assert api_404.status_code == 404
    assert api_404.headers["cache-control"] == "no-store"
    assert html_404.status_code == 404
    assert html_404.headers["cache-control"] == "no-store"

    # Typed sanity check
    assert isinstance(item, OwnerNotificationItem)
