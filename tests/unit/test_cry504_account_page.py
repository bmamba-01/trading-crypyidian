"""Kiểm thử đơn vị CRY-504: trang /admin/account, đổi mật khẩu và quản lý phiên."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

from trading_bot.admin.web_router import router as admin_web_router
from trading_bot.auth.cookies import SESSION_COOKIE_BASE_NAME
from trading_bot.auth.mfa_recovery import AccountSecurityError
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity


@dataclass
class _StubSessionSummary:
    id: UUID
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime
    idle_expires_at: datetime
    mfa_verified_at: datetime | None
    mfa_method: str | None
    is_current: bool


@dataclass
class _StubAuthService:
    role: Role = Role.OPERATOR
    current_session_id: UUID = field(default_factory=uuid4)
    other_session_id: UUID = field(default_factory=uuid4)
    csrf_token: str = "account-csrf-token"
    revoked_ids: list[UUID] = field(default_factory=list)

    async def authenticate(self, cookie_value: str | None) -> AuthIdentity:
        if cookie_value != "valid-cookie" or self.current_session_id in self.revoked_ids:
            raise AuthenticationFailure(401, "Phiên không hợp lệ")
        principal = Principal(
            workspace_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id=UUID("22222222-2222-2222-2222-222222222222"),
            membership_id=UUID("33333333-3333-3333-3333-333333333333"),
            roles=frozenset({self.role}),
            session_id=self.current_session_id,
            mfa_verified_at=datetime.now(UTC),
            mfa_method=MfaMethod.TOTP,
        )
        return AuthIdentity(email=f"{self.role.value}@example.test", principal=principal)

    async def issue_csrf_token(self, cookie_value: str | None) -> str:
        await self.authenticate(cookie_value)
        return self.csrf_token

    async def verify_csrf(self, cookie_value: str | None, csrf_token: str | None) -> None:
        await self.authenticate(cookie_value)
        if csrf_token != self.csrf_token:
            raise AuthenticationFailure(403, "Mã CSRF không hợp lệ")

    async def list_active_sessions(self, principal: Principal) -> list[_StubSessionSummary]:
        now = datetime.now(UTC)
        items = [
            _StubSessionSummary(
                id=principal.session_id,
                created_at=now - timedelta(hours=1),
                last_seen_at=now,
                expires_at=now + timedelta(hours=11),
                idle_expires_at=now + timedelta(minutes=30),
                mfa_verified_at=now,
                mfa_method="TOTP",
                is_current=True,
            ),
            _StubSessionSummary(
                id=self.other_session_id,
                created_at=now - timedelta(hours=2),
                last_seen_at=now - timedelta(minutes=15),
                expires_at=now + timedelta(hours=10),
                idle_expires_at=now + timedelta(minutes=15),
                mfa_verified_at=now - timedelta(hours=2),
                mfa_method="TOTP",
                is_current=False,
            ),
        ]
        return [item for item in items if item.id not in self.revoked_ids]

    async def revoke_session(
        self, principal: Principal, *, session_id: UUID, reason: str | None = None
    ) -> SimpleNamespace:
        del reason
        self.revoked_ids.append(session_id)
        return SimpleNamespace(
            session_id=session_id,
            membership_id=principal.membership_id,
            revoked_at=datetime.now(UTC),
        )


@dataclass
class _StubSecurityService:
    auth_service: _StubAuthService
    current_password: str = "OldStrongPass#2026"

    async def recovery_code_status(self, principal: Principal) -> dict[str, int]:
        del principal
        return {"remaining_codes": 7, "used_codes": 1}

    async def change_password(
        self, principal: Principal, *, current_password: str, new_password: str
    ) -> dict[str, object]:
        del principal
        if current_password != self.current_password:
            raise AccountSecurityError(401, "INVALID_PASSWORD", "Mật khẩu hiện tại không đúng.")
        if len(new_password) < 14:
            raise AccountSecurityError(422, "WEAK_PASSWORD", "Mật khẩu cần tối thiểu 14 ký tự.")
        self.current_password = new_password
        if self.auth_service.other_session_id not in self.auth_service.revoked_ids:
            self.auth_service.revoked_ids.append(self.auth_service.other_session_id)
        return {"changed": True}


def _build_app(
    role: Role = Role.OPERATOR,
) -> tuple[FastAPI, _StubAuthService, _StubSecurityService]:
    app = FastAPI()
    auth_service = _StubAuthService(role=role)
    sec_service = _StubSecurityService(auth_service=auth_service)
    app.state.auth_service = auth_service
    app.state.account_security_service = sec_service
    app.state.templates = Jinja2Templates(directory="src/trading_bot/templates")
    app.state.settings = SimpleNamespace(app_env="local", session_cookie_secure=False)
    app.include_router(admin_web_router)
    return app, auth_service, sec_service


@pytest.mark.parametrize("role", list(Role))
def test_account_page_accessible_for_all_roles(role: Role) -> None:
    """Cả 5 role đều xem được /admin/account với thông tin vai trò, quyền và phiên."""
    app, auth_service, _ = _build_app(role=role)
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE_BASE_NAME, "valid-cookie")

    resp = client.get("/admin/account?recovery_notice=1")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    assert f"{role.value}@example.test" in resp.text
    assert str(auth_service.other_session_id)[:8] in resp.text
    assert "còn 7 mã" in resp.text


def test_account_change_password_validation_and_success() -> None:
    """Đổi mật khẩu kiểm tra xác nhận/độ dài/mật khẩu cũ và thu hồi các phiên khác."""
    app, auth_service, sec_service = _build_app()
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE_BASE_NAME, "valid-cookie")

    mismatch = client.post(
        "/admin/account/password",
        data={
            "csrf_token": auth_service.csrf_token,
            "current_password": "OldStrongPass#2026",
            "new_password": "NewVeryStrongPass#2026",
            "confirm_password": "DifferentPass#2026",
        },
        follow_redirects=False,
    )
    assert mismatch.status_code == 422
    assert "không khớp" in mismatch.text

    short = client.post(
        "/admin/account/password",
        data={
            "csrf_token": auth_service.csrf_token,
            "current_password": "OldStrongPass#2026",
            "new_password": "short",
            "confirm_password": "short",
        },
        follow_redirects=False,
    )
    assert short.status_code == 422
    assert "14 ký tự" in short.text

    wrong_old = client.post(
        "/admin/account/password",
        data={
            "csrf_token": auth_service.csrf_token,
            "current_password": "wrong-password",
            "new_password": "NewVeryStrongPass#2026",
            "confirm_password": "NewVeryStrongPass#2026",
        },
        follow_redirects=False,
    )
    assert wrong_old.status_code == 401

    ok_resp = client.post(
        "/admin/account/password",
        data={
            "csrf_token": auth_service.csrf_token,
            "current_password": "OldStrongPass#2026",
            "new_password": "NewVeryStrongPass#2026",
            "confirm_password": "NewVeryStrongPass#2026",
        },
        follow_redirects=False,
    )
    assert ok_resp.status_code == 303
    assert ok_resp.headers["location"] == "/admin/account?password_changed=1"
    assert sec_service.current_password == "NewVeryStrongPass#2026"
    assert auth_service.other_session_id in auth_service.revoked_ids


def test_account_revoke_other_and_current_session() -> None:
    """Thu hồi phiên khác redirect /admin/account; thu hồi phiên hiện tại xóa cookie -> login."""
    app, auth_service, _ = _build_app()
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE_BASE_NAME, "valid-cookie")

    other_resp = client.post(
        f"/admin/account/sessions/{auth_service.other_session_id}/revoke",
        data={"csrf_token": auth_service.csrf_token},
        follow_redirects=False,
    )
    assert other_resp.status_code == 303
    assert other_resp.headers["location"] == "/admin/account?session_revoked=1"
    assert auth_service.other_session_id in auth_service.revoked_ids

    cur_resp = client.post(
        f"/admin/account/sessions/{auth_service.current_session_id}/revoke",
        data={"csrf_token": auth_service.csrf_token},
        follow_redirects=False,
    )
    assert cur_resp.status_code == 303
    assert cur_resp.headers["location"] == "/admin/login"
    assert "Max-Age=0" in cur_resp.headers.get("set-cookie", "")
