"""Kiểm thử đơn vị CRY-506: RBAC và giao diện /admin/members, /admin/invite."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pyotp
import pytest
from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

from trading_bot.admin.members_web_router import router as members_web_router
from trading_bot.admin.web_router import LOGIN_CSRF_COOKIE
from trading_bot.admin.web_router import router as admin_web_router
from trading_bot.auth.cookies import SESSION_COOKIE_BASE_NAME
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity

WORKSPACE_ID = UUID("11111111-1111-1111-1111-111111111111")
MEMBER_ID = UUID("44444444-4444-4444-4444-444444444444")
INVITE_ID = UUID("55555555-5555-5555-5555-555555555555")


@dataclass
class _StubAuthService:
    role: Role = Role.OWNER
    csrf_token: str = "cry506-csrf"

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

    async def list_active_sessions(self, principal: Principal) -> list[object]:
        del principal
        return []


@dataclass
class _StubMemberWebService:
    role_updated_to: Role | None = None
    sessions_revoked_for: UUID | None = None
    created_invite_email: str | None = None
    revoked_invite_id: UUID | None = None
    accepted_invites: list[str] = field(default_factory=list)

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
        invitations = [
            {
                "id": str(INVITE_ID),
                "email": "pending@crypidian.io",
                "role": "analyst_reviewer",
                "role_label": "Phân tích & Đánh giá (Analyst Reviewer)",
                "status": "PENDING",
                "expires_at_text": "04/12 10:00",
            }
        ]
        return members, invitations

    async def update_member_role(
        self, principal: Principal, *, membership_id: UUID, role: Role
    ) -> None:
        del principal, membership_id
        self.role_updated_to = role

    async def revoke_all_sessions(self, principal: Principal, *, membership_id: UUID) -> None:
        del principal
        self.sessions_revoked_for = membership_id

    async def create_invitation(
        self,
        principal: Principal,
        *,
        email: str,
        role: Role,
        expires_hours: int,
        reason: str,
    ) -> str:
        del principal, role, expires_hours, reason
        self.created_invite_email = email
        return "invite-raw-token-123"

    async def revoke_invitation(self, principal: Principal, *, invitation_id: UUID) -> None:
        del principal
        self.revoked_invite_id = invitation_id

    async def accept_invitation(
        self,
        *,
        workspace_id: UUID,
        invite_token: str,
        password: str,
        totp_secret: str,
    ) -> None:
        del workspace_id, password, totp_secret
        self.accepted_invites.append(invite_token)


@dataclass
class _StubSecurityService:
    async def recovery_code_status(self, principal: Principal) -> dict[str, int]:
        del principal
        return {"remaining_codes": 8, "used_codes": 0}

    async def admin_reset_member_mfa(
        self,
        principal: Principal,
        *,
        target_membership_id: UUID,
        current_password: str,
        reason: str,
        identity_verified: bool,
        issue_one_time_recovery_code: bool,
    ) -> dict[str, object]:
        del principal, target_membership_id, current_password, reason
        del identity_verified, issue_one_time_recovery_code
        return {"reset": True, "one_time_recovery_code": "ONE-TIME-REC-99"}


def _build_app(
    role: Role = Role.OWNER,
) -> tuple[FastAPI, _StubAuthService, _StubMemberWebService]:
    app = FastAPI()
    auth_service = _StubAuthService(role=role)
    member_service = _StubMemberWebService()
    app.state.auth_service = auth_service
    app.state.member_admin_web_service = member_service
    app.state.account_security_service = _StubSecurityService()
    app.state.templates = Jinja2Templates(directory="src/trading_bot/templates")
    app.state.settings = SimpleNamespace(app_env="local", session_cookie_secure=False)
    app.include_router(admin_web_router)
    app.include_router(members_web_router)
    return app, auth_service, member_service


@pytest.mark.parametrize(
    "role",
    [Role.RISK_ADMIN, Role.STRATEGY_ADMIN, Role.OPERATOR, Role.ANALYST_REVIEWER],
)
def test_non_owner_denied_members_page_and_sidebar_hides_link(role: Role) -> None:
    """Non-owner bị chặn 403 ở /admin/members và không thấy mục Thành viên trên sidebar."""
    app, _, _ = _build_app(role=role)
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE_BASE_NAME, "valid-cookie")

    account_resp = client.get("/admin/account")
    assert account_resp.status_code == 200
    assert 'href="/admin/members"' not in account_resp.text

    members_resp = client.get("/admin/members")
    assert members_resp.status_code == 403


def test_owner_can_manage_members_invitations_and_mfa_reset() -> None:
    """Owner xem được /admin/members, đổi role, thu hồi phiên, reset MFA và mời/thu hồi."""
    app, auth_service, member_service = _build_app(role=Role.OWNER)
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE_BASE_NAME, "valid-cookie")

    account_resp = client.get("/admin/account")
    assert 'href="/admin/members"' in account_resp.text

    page = client.get("/admin/members")
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    assert "operator@crypidian.io" in page.text

    role_resp = client.post(
        f"/admin/members/{MEMBER_ID}/role",
        data={"csrf_token": auth_service.csrf_token, "role": "risk_admin"},
        follow_redirects=False,
    )
    assert role_resp.status_code == 303
    assert member_service.role_updated_to is Role.RISK_ADMIN

    revoke_resp = client.post(
        f"/admin/members/{MEMBER_ID}/sessions/revoke-all",
        data={"csrf_token": auth_service.csrf_token},
        follow_redirects=False,
    )
    assert revoke_resp.status_code == 303
    assert member_service.sessions_revoked_for == MEMBER_ID

    mfa_resp = client.post(
        f"/admin/members/{MEMBER_ID}/mfa-reset",
        data={
            "csrf_token": auth_service.csrf_token,
            "current_password": "OwnerPass#2026",
            "reason": "Thành viên mất điện thoại",
            "identity_verified": "1",
        },
        follow_redirects=False,
    )
    assert mfa_resp.status_code == 200
    assert "ONE-TIME-REC-99" in mfa_resp.text

    inv_resp = client.post(
        "/admin/members/invitations",
        data={
            "csrf_token": auth_service.csrf_token,
            "email": "new@crypidian.io",
            "role": "operator",
            "expires_hours": "24",
            "reason": "Nhân sự mới",
        },
        follow_redirects=False,
    )
    assert inv_resp.status_code == 200
    assert "invite-raw-token-123" in inv_resp.text
    assert member_service.created_invite_email == "new@crypidian.io"

    rev_inv_resp = client.post(
        f"/admin/members/invitations/{INVITE_ID}/revoke",
        data={"csrf_token": auth_service.csrf_token},
        follow_redirects=False,
    )
    assert rev_inv_resp.status_code == 303
    assert member_service.revoked_invite_id == INVITE_ID


def test_accept_invite_sets_password_and_verifies_totp() -> None:
    """GET/POST /admin/invite render QR SVG và xác nhận TOTP + mật khẩu >= 14 ký tự."""
    app, _, member_service = _build_app(role=Role.OWNER)
    client = TestClient(app)

    inv_page = client.get(f"/admin/invite?workspace={WORKSPACE_ID}&token=tok-123")
    assert inv_page.status_code == 200
    assert '<svg xmlns="http://www.w3.org/2000/svg"' in inv_page.text
    csrf_cookie = inv_page.cookies.get(LOGIN_CSRF_COOKIE)
    assert csrf_cookie

    import re

    secret_m = re.search(r'id="invite-totp-secret"[^>]*>([A-Z2-7]+)<', inv_page.text)
    signed_m = re.search(r'name="signed_totp_secret" value="([^"]+)"', inv_page.text)
    assert secret_m is not None
    assert signed_m is not None
    otp = pyotp.TOTP(secret_m.group(1)).now()

    post_resp = client.post(
        "/admin/invite",
        data={
            "csrf_token": csrf_cookie,
            "workspace": str(WORKSPACE_ID),
            "invite_token": "tok-123",
            "password": "InvitedStrongPass#2026",
            "confirm_password": "InvitedStrongPass#2026",
            "totp_code": otp,
            "signed_totp_secret": signed_m.group(1),
        },
        follow_redirects=False,
    )
    assert post_resp.status_code == 303
    assert post_resp.headers["location"] == "/admin/login?invited=1"
    assert member_service.accepted_invites == ["tok-123"]
