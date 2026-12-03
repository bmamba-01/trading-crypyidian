"""Kiểm thử đơn vị CRY-507: luồng đặt lại mật khẩu có kiểm soát từ Owner."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID, uuid4

from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

from trading_bot.admin.members_web_router import router as members_web_router
from trading_bot.admin.web_router import LOGIN_CSRF_COOKIE
from trading_bot.admin.web_router import router as admin_web_router
from trading_bot.auth.cookies import SESSION_COOKIE_BASE_NAME
from trading_bot.auth.password_reset import PasswordResetError
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity
from trading_bot.auth.shared_limiter import SharedAuthRateLimiter
from trading_bot.config.settings import AppSettings
from trading_bot.observability.redaction import contains_secret_canary, redact_value

WORKSPACE_ID = UUID("11111111-1111-1111-1111-111111111111")
MEMBER_ID = UUID("44444444-4444-4444-4444-444444444444")


@dataclass
class _StubAuthService:
    role: Role = Role.OWNER
    csrf_token: str = "cry507-csrf"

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
        return AuthIdentity(email=f"{self.role.value}@crypidian.io", principal=principal)

    async def issue_csrf_token(self, cookie_value: str | None) -> str:
        await self.authenticate(cookie_value)
        return self.csrf_token

    async def verify_csrf(self, cookie_value: str | None, csrf_token: str | None) -> None:
        await self.authenticate(cookie_value)
        if csrf_token != self.csrf_token:
            raise AuthenticationFailure(403, "Mã CSRF không hợp lệ")


@dataclass
class _StubMemberWebService:
    async def list_workspace_directory(
        self, workspace_id: UUID
    ) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        del workspace_id
        members = [
            {
                "membership_id": str(MEMBER_ID),
                "email": "operator@crypidian.io",
                "status": "ACTIVE",
                "roles": ["operator"],
                "primary_role": "operator",
                "mfa_enabled": True,
                "active_sessions": 2,
                "created_at_text": "03/12 10:00",
            }
        ]
        return members, []


@dataclass
class _StubPasswordResetService:
    issued_tokens: set[str] = field(default_factory=lambda: {"one-time-reset-tok"})
    used_tokens: set[str] = field(default_factory=set)

    async def issue_reset_token(
        self,
        principal: Principal,
        *,
        target_membership_id: UUID,
        current_password: str,
        reason: str,
        ttl_minutes: int = 20,
    ) -> dict[str, object]:
        del target_membership_id, reason, ttl_minutes
        if current_password != "OwnerStrong#2026":
            raise PasswordResetError(403, "INVALID_OWNER_PASSWORD", "Mật khẩu Owner không đúng.")
        token = "one-time-reset-tok"
        self.issued_tokens.add(token)
        return {
            "reset_token": token,
            "expires_at": datetime.now(UTC).isoformat(),
            "reset_path": f"/admin/reset-password?workspace={principal.workspace_id}&token={token}",
        }

    async def consume_reset_token(
        self,
        *,
        workspace_id: UUID,
        reset_token: str,
        new_password: str,
        totp_code: str | None = None,
    ) -> dict[str, object]:
        del workspace_id, new_password, totp_code
        if reset_token in self.used_tokens:
            raise PasswordResetError(401, "TOKEN_USED", "Token đặt lại mật khẩu đã được sử dụng.")
        if reset_token not in self.issued_tokens:
            raise PasswordResetError(401, "TOKEN_INVALID", "Token đặt lại mật khẩu không hợp lệ.")
        self.used_tokens.add(reset_token)
        return {"reset": True, "revoked_sessions": 2}


def _build_client(role: Role = Role.OWNER) -> tuple[TestClient, _StubPasswordResetService]:
    app = FastAPI()
    reset_service = _StubPasswordResetService()
    app.state.auth_service = _StubAuthService(role=role)
    app.state.member_admin_web_service = _StubMemberWebService()
    app.state.password_reset_service = reset_service
    app.state.login_limiter = SharedAuthRateLimiter()
    app.state.settings = AppSettings(app_env="local", auth_test_totp_enabled=False, _env_file=None)
    app.state.templates = Jinja2Templates(directory="src/trading_bot/templates")
    app.include_router(admin_web_router)
    app.include_router(members_web_router)
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE_BASE_NAME, "valid-cookie")
    return client, reset_service


def test_login_page_links_to_reset_password() -> None:
    """Trang /admin/login phải có liên kết rõ ràng tới /admin/reset-password."""
    client, _ = _build_client()
    client.cookies.clear()
    response = client.get("/admin/login")
    assert response.status_code == 200
    assert "/admin/reset-password" in response.text


def test_non_owner_cannot_issue_password_reset_token() -> None:
    """Role không phải Owner bị chặn 403 khi cấp token đặt lại mật khẩu."""
    client, _ = _build_client(role=Role.OPERATOR)
    response = client.post(
        f"/admin/members/{MEMBER_ID}/password-reset-token",
        data={
            "csrf_token": "cry507-csrf",
            "current_password": "OwnerStrong#2026",
            "reason": "Hỗ trợ thành viên",
        },
    )
    assert response.status_code == 403


def test_owner_issues_one_time_password_reset_link() -> None:
    """Owner cấp thành công liên kết đặt lại mật khẩu một lần trên /admin/members."""
    client, _ = _build_client(role=Role.OWNER)
    response = client.post(
        f"/admin/members/{MEMBER_ID}/password-reset-token",
        data={
            "csrf_token": "cry507-csrf",
            "current_password": "OwnerStrong#2026",
            "reason": "Thành viên quên mật khẩu",
        },
    )
    assert response.status_code == 200
    assert 'id="created-reset-url"' in response.text
    assert (
        f"/admin/reset-password?workspace={WORKSPACE_ID}&amp;token=one-time-reset-tok"
        in response.text
    )


def test_reset_password_validation_and_single_use_flow() -> None:
    """Kiểm tra CSRF, chính sách mật khẩu >= 14 ký tự, thành công và chống tái sử dụng token."""
    client, _ = _build_client()
    client.cookies.clear()

    page = client.get(f"/admin/reset-password?workspace={WORKSPACE_ID}&token=one-time-reset-tok")
    assert page.status_code == 200
    assert page.headers.get("cache-control") == "no-store"
    assert page.headers.get("referrer-policy") == "no-referrer"
    csrf = client.cookies.get(LOGIN_CSRF_COOKIE)
    assert csrf

    bad_csrf = client.post(
        "/admin/reset-password",
        data={
            "csrf_token": "wrong-csrf",
            "workspace": str(WORKSPACE_ID),
            "reset_token": "one-time-reset-tok",
            "new_password": "NewStrongPass#2026",
            "confirm_password": "NewStrongPass#2026",
        },
    )
    assert bad_csrf.status_code == 403
    csrf = client.cookies.get(LOGIN_CSRF_COOKIE)
    assert csrf

    short_pw = client.post(
        "/admin/reset-password",
        data={
            "csrf_token": csrf,
            "workspace": str(WORKSPACE_ID),
            "reset_token": "one-time-reset-tok",
            "new_password": "short",
            "confirm_password": "short",
        },
    )
    assert short_pw.status_code == 422
    csrf = client.cookies.get(LOGIN_CSRF_COOKIE)
    assert csrf

    bad_token = client.post(
        "/admin/reset-password",
        data={
            "csrf_token": csrf,
            "workspace": str(WORKSPACE_ID),
            "reset_token": "unknown-token",
            "new_password": "NewStrongPass#2026",
            "confirm_password": "NewStrongPass#2026",
        },
    )
    assert bad_token.status_code == 401
    csrf = client.cookies.get(LOGIN_CSRF_COOKIE)
    assert csrf

    success = client.post(
        "/admin/reset-password",
        data={
            "csrf_token": csrf,
            "workspace": str(WORKSPACE_ID),
            "reset_token": "one-time-reset-tok",
            "new_password": "NewStrongPass#2026",
            "confirm_password": "NewStrongPass#2026",
        },
        follow_redirects=False,
    )
    assert success.status_code == 303
    assert success.headers.get("location") == "/admin/login?password_reset=1"

    # Mở lại form mới để kiểm tra token cũ không thể tái sử dụng.
    page2 = client.get(f"/admin/reset-password?workspace={WORKSPACE_ID}&token=one-time-reset-tok")
    assert page2.status_code == 200
    csrf2 = client.cookies.get(LOGIN_CSRF_COOKIE)
    assert csrf2
    reused = client.post(
        "/admin/reset-password",
        data={
            "csrf_token": csrf2,
            "workspace": str(WORKSPACE_ID),
            "reset_token": "one-time-reset-tok",
            "new_password": "AnotherStrongPass#2026",
            "confirm_password": "AnotherStrongPass#2026",
        },
    )
    assert reused.status_code == 401


def test_reset_password_payload_is_redacted_in_logs() -> None:
    """Canary đảm bảo reset_token và new_password luôn bị che khỏi log."""
    redacted = redact_value(
        {
            "workspace": str(WORKSPACE_ID),
            "reset_token": "raw-reset-secret-123",
            "new_password": "NewStrongPass#2026",
            "confirm_password": "NewStrongPass#2026",
        }
    )
    assert not contains_secret_canary(redacted, ("raw-reset-secret-123", "NewStrongPass#2026"))
