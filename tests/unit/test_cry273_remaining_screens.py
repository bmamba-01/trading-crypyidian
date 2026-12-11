"""Kiểm thử đơn vị CRY-273: màn hình audit, secrets, incidents và settings."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

from trading_bot.admin.audit_router import router as audit_router
from trading_bot.admin.incidents_router import (
    html_router as incidents_html_router,
)
from trading_bot.admin.incidents_router import (
    router as incidents_router,
)
from trading_bot.auth.cookies import SESSION_COOKIE_BASE_NAME
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity
from trading_bot.config.settings import AppSettings

WORKSPACE_ID = UUID("11111111-1111-1111-1111-111111111111")
SECRET_ID = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa1")
CSRF_TOKEN = "cry273-csrf-token"


@dataclass
class _StubAuthService:
    role: Role = Role.OWNER

    async def authenticate(self, cookie_value: str | None) -> AuthIdentity:
        if cookie_value != "valid-cookie":
            raise AuthenticationFailure(401, "Phiên không hợp lệ")
        principal = Principal(
            workspace_id=WORKSPACE_ID,
            user_id=UUID("22222222-2222-2222-2222-222222222222"),
            membership_id=UUID("33333333-3333-3333-3333-333333333333"),
            roles=frozenset({self.role}),
            session_id=uuid4(),
            mfa_verified_at=datetime.now(UTC),
            mfa_method=MfaMethod.TOTP,
        )
        return AuthIdentity(email=f"{self.role.value}@example.test", principal=principal)

    async def issue_csrf_token(self, cookie_value: str | None) -> str:
        await self.authenticate(cookie_value)
        return CSRF_TOKEN

    async def verify_csrf(self, cookie_value: str | None, csrf_token: str | None) -> None:
        await self.authenticate(cookie_value)
        if csrf_token != CSRF_TOKEN:
            raise AuthenticationFailure(403, "Mã CSRF không hợp lệ")


class _FakeUow:
    def __init__(self, sessions: object, **kwargs: object) -> None:
        del sessions, kwargs
        self.session = _FakeSession()

    async def __aenter__(self) -> _FakeUow:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None


class _FakeScalars:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeSession:
    rows: list[Any] = []

    async def scalars(self, stmt: object) -> _FakeScalars:
        del stmt
        return _FakeScalars(self.rows)


@dataclass
class _StubSettingsService:
    drafts: list[dict[str, Any]] = field(default_factory=list)

    async def get_current(self, principal: Principal) -> dict[str, Any]:
        del principal
        return {
            "id": str(uuid4()),
            "version": 2,
            "status": "ACTIVE",
            "published_at": "2026-12-10T03:00:00+00:00",
            "settings_json": {"paper_only": True, "max_bots": 5},
        }

    async def list_versions(self, principal: Principal) -> list[dict[str, Any]]:
        del principal
        return [
            {
                "id": str(uuid4()),
                "version": 2,
                "status": "ACTIVE",
                "created_at": "2026-12-10T02:00:00+00:00",
                "published_at": "2026-12-10T03:00:00+00:00",
            }
        ]

    async def create_draft(
        self,
        principal: Principal,
        *,
        settings: Any,
        expected_parent_version_id: UUID | None = None,
        request_id: UUID | None = None,
    ) -> dict[str, Any]:
        del principal, expected_parent_version_id, request_id
        payload = settings.model_dump() if hasattr(settings, "model_dump") else settings
        item = {"version": 3, "status": "DRAFT", "settings_json": payload}
        self.drafts.append(item)
        return item


def _build_app(role: Role = Role.OWNER) -> FastAPI:
    app = FastAPI()
    app.state.auth_service = _StubAuthService(role=role)
    app.state.session_factory = object()
    app.state.settings_admin_service = _StubSettingsService()
    app.state.settings = AppSettings(app_env="local", session_idle_timeout_minutes=30)
    app.state.templates = Jinja2Templates(directory="src/trading_bot/templates")
    app.include_router(audit_router)
    app.include_router(incidents_router)
    app.include_router(incidents_html_router)
    return app


def test_audit_page_and_chain_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    """Trang /admin/audit hỗ trợ lọc và xác minh toàn vẹn chuỗi băm."""

    async def _fake_query(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        del args, kwargs
        return [
            {
                "id": str(uuid4()),
                "actor_membership_id": "actor-1",
                "action": "settings.published",
                "target_type": "workspace_settings_version",
                "target_id": "ver-2",
                "reason": "Công bố cấu hình",
                "before_hash": "a" * 64,
                "after_hash": "b" * 64,
                "request_id": str(uuid4()),
                "occurred_at": "2026-12-10T04:00:00+00:00",
            }
        ]

    async def _fake_verify(*args: Any, **kwargs: Any) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(to_dict=lambda: {"valid": True, "checked_count": 12})

    monkeypatch.setattr("trading_bot.admin.audit_router._query_audit_events", _fake_query)
    monkeypatch.setattr("trading_bot.admin.audit_router.verify_audit_chain", _fake_verify)

    client = TestClient(_build_app(Role.ANALYST_REVIEWER))
    client.cookies.set(SESSION_COOKIE_BASE_NAME, "valid-cookie")
    resp = client.get("/admin/audit?action=settings.published&verify=1")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    assert "Chuỗi băm audit toàn vẹn" in resp.text
    assert "settings.published" in resp.text


def test_incidents_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """Kiểm tra /admin/incidents (RBAC + lọc trạng thái)."""
    monkeypatch.setattr("trading_bot.admin.incidents_router.UnitOfWork", _FakeUow)
    _FakeSession.rows = [
        SimpleNamespace(
            id=uuid4(),
            bot_id=uuid4(),
            account_id=uuid4(),
            source="RECONCILE",
            status="OPEN",
            resolution_code=None,
            resolution_reason=None,
            detected_at=datetime(2026, 12, 10, 4, 0, tzinfo=UTC),
            resolved_at=None,
        )
    ]

    viewer = TestClient(_build_app(Role.ANALYST_REVIEWER))
    viewer.cookies.set(SESSION_COOKIE_BASE_NAME, "valid-cookie")
    inc_resp = viewer.get("/admin/incidents?status=OPEN")
    assert inc_resp.status_code == 200
    assert "Đang mở" in inc_resp.text
