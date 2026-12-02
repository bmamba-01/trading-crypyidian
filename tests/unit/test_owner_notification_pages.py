"""Unit test cho WP-04F Task 6 (CRY-484): HTML pages, deep link HTTPS và redaction."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

from trading_bot.admin.owner_notifications_router import (
    _OWNER_READ_POLICY,
)
from trading_bot.admin.owner_notifications_router import (
    html_router as owner_notifications_html_router,
)
from trading_bot.admin.session_redirect import login_url, safe_next_path
from trading_bot.application.operational_alert_outbox import (
    build_owner_notification_deep_link,
    normalize_admin_public_base_url,
)
from trading_bot.application.owner_notifications import OwnerNotificationItem, OwnerNotificationPage
from trading_bot.auth.policy import Principal, Role
from trading_bot.auth.router import current_identity
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = ROOT / "src/trading_bot/templates"
STATIC_DIR = ROOT / "src/trading_bot/static"


def _identity(role: Role) -> AuthIdentity:
    return AuthIdentity(
        principal=Principal(
            user_id=uuid4(),
            membership_id=uuid4(),
            workspace_id=uuid4(),
            roles=frozenset({role}),
            mfa_verified_at=datetime.now(UTC),
        ),
        email="owner@crypidian.io",
    )


class _DummyUow:
    def __init__(self, sessions: object, **kwargs: object) -> None:
        del sessions, kwargs
        self.session = object()

    async def __aenter__(self) -> _DummyUow:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None


def _build_html_app(identity_obj: AuthIdentity | None) -> FastAPI:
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
    app.include_router(owner_notifications_html_router)

    def _auth_dep() -> AuthIdentity:
        if identity_obj is None:
            raise AuthenticationFailure(401, "Chưa đăng nhập.")
        return identity_obj

    app.dependency_overrides[current_identity] = _auth_dep
    if _OWNER_READ_POLICY.dependency is not None:
        app.dependency_overrides[_OWNER_READ_POLICY.dependency] = _auth_dep
    return app


def test_deep_link_enforces_https_and_configured_host() -> None:
    eid = UUID("11111111-1111-4111-8111-111111111111")
    assert (
        build_owner_notification_deep_link(eid, admin_base_url="") == f"/admin/notifications/{eid}"
    )
    assert (
        build_owner_notification_deep_link(eid, admin_base_url="https://admin.crypidian.io/")
        == f"https://admin.crypidian.io/admin/notifications/{eid}"
    )

    for bad_url in (
        "http://admin.crypidian.io",
        "javascript:alert(1)",
        "//evil.com",
        "https://user:pass@admin.crypidian.io",
        "https://admin.crypidian.io?next=evil",
        "https://admin.crypidian.io#frag",
        "https:///missing-host",
    ):
        with pytest.raises(ValueError, match="ADMIN_PUBLIC_BASE_URL"):
            normalize_admin_public_base_url(bad_url)


def test_safe_next_path_for_owner_notifications_and_blocks_open_redirect() -> None:
    eid = uuid4()
    assert safe_next_path("/admin/notifications") == "/admin/notifications"
    assert safe_next_path(f"/admin/notifications/{eid}") == f"/admin/notifications/{eid}"
    assert (
        login_url(f"/admin/notifications/{eid}")
        == f"/admin/login?next=%2Fadmin%2Fnotifications%2F{eid}"
    )
    for bad in ("//evil.com/admin/notifications", "https://evil.com", "/admin/login", "/api/v1/x"):
        assert safe_next_path(bad) is None


def test_html_pages_no_store_role_gate_login_redirect_and_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    eid = uuid4()
    item = OwnerNotificationItem(
        event_id=eid,
        event_type="bot.paused",
        category="runtime",
        title_vi="Tạm dừng bot",
        mode="PAPER",
        reason="Tạm dừng [ĐÃ ẨN BÍ MẬT]",
        admin_link="/admin/bots/123",
        aggregate_type="bot_instance",
        aggregate_id=uuid4(),
        occurred_at=datetime(2026, 12, 2, 2, 0, tzinfo=UTC),
        created_at=datetime(2026, 12, 2, 2, 0, tzinfo=UTC),
        delivery_mode="TELEGRAM_PUSH",
        delivery_status="SENT",
        delivery_attempts=1,
        delivery_last_error_code=None,
        delivery_completed_at=datetime(2026, 12, 2, 2, 1, tzinfo=UTC),
        summary_fields={"entry_state": "PAUSED"},
    )
    monkeypatch.setattr("trading_bot.admin.owner_notifications_router.UnitOfWork", _DummyUow)

    async def _fake_list(*args: object, **kwargs: object) -> OwnerNotificationPage:
        del args, kwargs
        return OwnerNotificationPage(items=(item,), next_cursor=None)

    async def _fake_get(*args: object, **kwargs: object) -> OwnerNotificationItem | None:
        del args, kwargs
        return item

    monkeypatch.setattr(
        "trading_bot.admin.owner_notifications_router.list_owner_notifications",
        _fake_list,
    )
    monkeypatch.setattr(
        "trading_bot.admin.owner_notifications_router.get_owner_notification",
        _fake_get,
    )

    # 1. Unauthenticated browser navigation -> 303 redirect về /admin/login?next=...
    anon_client = TestClient(_build_html_app(None), follow_redirects=False)
    r_anon = anon_client.get(
        f"/admin/notifications/{eid}",
        headers={"Accept": "text/html", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"},
    )
    assert r_anon.status_code == 303
    assert r_anon.headers["location"] == f"/admin/login?next=%2Fadmin%2Fnotifications%2F{eid}"
    assert r_anon.headers["cache-control"] == "no-store"

    # 2. Non-Owner -> 403
    op_client = TestClient(_build_html_app(_identity(Role.OPERATOR)))
    assert op_client.get("/admin/notifications").status_code == 403
    assert op_client.get(f"/admin/notifications/{eid}").status_code == 403

    # 3. Owner -> 200, no-store, không rò rỉ chat_id/telegram_user_id/raw diff
    owner_client = TestClient(_build_html_app(_identity(Role.OWNER)))
    r_list = owner_client.get("/admin/notifications")
    assert r_list.status_code == 200
    assert r_list.headers["cache-control"] == "no-store"
    assert "Lịch sử thông báo Owner" in r_list.text
    assert str(eid) in r_list.text

    r_detail = owner_client.get(f"/admin/notifications/{eid}")
    assert r_detail.status_code == 200
    assert r_detail.headers["cache-control"] == "no-store"
    assert "Tạm dừng bot" in r_detail.text
    assert "chat_id" not in r_detail.text
    assert "telegram_user_id" not in r_detail.text

    # 4. Missing event -> 404 no-store
    async def _fake_none(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(
        "trading_bot.admin.owner_notifications_router.get_owner_notification",
        _fake_none,
    )
    r_missing = owner_client.get(f"/admin/notifications/{uuid4()}")
    assert r_missing.status_code == 404
    assert r_missing.headers["cache-control"] == "no-store"
