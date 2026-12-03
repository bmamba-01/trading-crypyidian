"""Kiểm thử đơn vị CRY-505: sinh QR SVG nội bộ, xoay TOTP 2FA và tạo lại mã khôi phục."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pyotp
from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

from trading_bot.admin.qr_svg import build_qr_matrix, render_qr_svg
from trading_bot.admin.web_router import router as admin_web_router
from trading_bot.auth.cookies import SESSION_COOKIE_BASE_NAME
from trading_bot.auth.mfa_recovery import AccountSecurityError
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity


def test_qr_svg_renders_valid_internal_svg_without_external_urls() -> None:
    """render_qr_svg sinh thẻ SVG nội bộ với finder pattern hợp lệ, không gọi CDN ngoài."""
    uri = (
        "otpauth://totp/Crypidian:owner%40crypidian.local"
        "?secret=JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP&issuer=Crypidian"
    )
    matrix = build_qr_matrix(uri)
    size = len(matrix)
    assert size >= 29  # >= Version 3 cho ~95 byte
    # Kiểm tra 3 finder pattern 7x7 ở 3 góc (trên-trái, trên-phải, dưới-trái).
    assert all(matrix[0][c] for c in range(7))
    assert all(matrix[0][size - 7 + c] for c in range(7))
    assert all(matrix[size - 7][c] for c in range(7))

    svg = render_qr_svg(uri)
    assert svg.startswith('<svg xmlns="http://www.w3.org/2000/svg"')
    assert "<path d=" in svg
    assert "https://" not in svg
    assert "http://chart" not in svg


@dataclass
class _StubAuthService:
    csrf_token: str = "cry505-csrf"

    async def authenticate(self, cookie_value: str | None) -> AuthIdentity:
        if cookie_value != "valid-cookie":
            raise AuthenticationFailure(401, "Phiên không hợp lệ")
        principal = Principal(
            workspace_id=UUID("11111111-1111-1111-1111-111111111111"),
            user_id=UUID("22222222-2222-2222-2222-222222222222"),
            membership_id=UUID("33333333-3333-3333-3333-333333333333"),
            roles=frozenset({Role.OWNER}),
            session_id=uuid4(),
            mfa_verified_at=datetime.now(UTC),
            mfa_method=MfaMethod.TOTP,
        )
        return AuthIdentity(email="owner@crypidian.local", principal=principal)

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
class _StubSecurityService:
    pending_factor_id: UUID = field(default_factory=uuid4)
    pending_secret: str = field(default_factory=pyotp.random_base32)
    activated: bool = False
    remaining_codes: int = 8
    recovery_code_generation_calls: int = 0

    async def recovery_code_status(self, principal: Principal) -> dict[str, int]:
        del principal
        return {"remaining_codes": self.remaining_codes, "used_codes": 0}

    async def initiate_totp_rotation(
        self,
        principal: Principal,
        *,
        current_password: str,
        current_code: str | None = None,
    ) -> dict[str, object]:
        del principal, current_code
        if current_password != "StrongPass#2026":
            raise AccountSecurityError(401, "INVALID_PASSWORD", "Mật khẩu hiện tại không đúng.")
        uri = pyotp.TOTP(self.pending_secret).provisioning_uri(
            name="owner@crypidian.local", issuer_name="Crypidian"
        )
        return {
            "factor_id": str(self.pending_factor_id),
            "mfa_setup_uri": uri,
            "status": "pending_verification",
        }

    async def confirm_totp_rotation(
        self, principal: Principal, *, factor_id: UUID, code: str
    ) -> dict[str, object]:
        del principal
        if factor_id != self.pending_factor_id or not pyotp.TOTP(self.pending_secret).verify(code):
            raise AccountSecurityError(401, "INVALID_TOTP_CODE", "Mã xác thực TOTP không hợp lệ.")
        self.activated = True
        return {"activated": True, "factor_id": str(factor_id)}

    async def regenerate_recovery_codes(
        self, principal: Principal, *, current_password: str
    ) -> dict[str, object]:
        del principal
        if current_password != "StrongPass#2026":
            raise AccountSecurityError(401, "INVALID_PASSWORD", "Mật khẩu hiện tại không đúng.")
        self.recovery_code_generation_calls += 1
        self.remaining_codes = 8
        return {
            "recovery_codes": [f"CODE-000{i}-XY" for i in range(1, 9)],
            "count": 8,
        }


def _build_app() -> tuple[FastAPI, _StubAuthService, _StubSecurityService]:
    app = FastAPI()
    auth_service = _StubAuthService()
    sec_service = _StubSecurityService()
    app.state.auth_service = auth_service
    app.state.account_security_service = sec_service
    app.state.templates = Jinja2Templates(directory="src/trading_bot/templates")
    app.state.settings = SimpleNamespace(app_env="local", session_cookie_secure=False)
    app.include_router(admin_web_router)
    return app, auth_service, sec_service


def test_totp_rotation_qr_and_confirm_flow() -> None:
    """POST /account/totp/rotate sinh QR SVG + secret; confirm với pyotp kích hoạt -> 303."""
    app, auth_service, sec_service = _build_app()
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE_BASE_NAME, "valid-cookie")

    rot_resp = client.post(
        "/admin/account/totp/rotate",
        data={"csrf_token": auth_service.csrf_token, "current_password": "StrongPass#2026"},
        follow_redirects=False,
    )
    assert rot_resp.status_code == 200
    assert rot_resp.headers["cache-control"] == "no-store"
    assert '<svg xmlns="http://www.w3.org/2000/svg"' in rot_resp.text
    assert sec_service.pending_secret in rot_resp.text

    bad_confirm = client.post(
        "/admin/account/totp/confirm",
        data={
            "csrf_token": auth_service.csrf_token,
            "factor_id": str(sec_service.pending_factor_id),
            "code": "000000",
        },
        follow_redirects=False,
    )
    assert bad_confirm.status_code == 401
    assert sec_service.activated is False

    otp = pyotp.TOTP(sec_service.pending_secret).now()
    ok_confirm = client.post(
        "/admin/account/totp/confirm",
        data={
            "csrf_token": auth_service.csrf_token,
            "factor_id": str(sec_service.pending_factor_id),
            "code": otp,
        },
        follow_redirects=False,
    )
    assert ok_confirm.status_code == 303
    assert ok_confirm.headers["location"] == "/admin/account?totp_rotated=1"
    assert sec_service.activated is True


def test_regenerate_recovery_codes_displays_once() -> None:
    """Tạo lại bộ mã khôi phục hiển thị plaintext 1 lần; GET lại không còn hiển thị mã thô."""
    app, auth_service, sec_service = _build_app()
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE_BASE_NAME, "valid-cookie")

    regen_resp = client.post(
        "/admin/account/recovery-codes/regenerate",
        data={"csrf_token": auth_service.csrf_token, "current_password": "StrongPass#2026"},
        follow_redirects=False,
    )
    assert regen_resp.status_code == 200
    assert regen_resp.headers["cache-control"] == "no-store"
    assert "CODE-0001-XY" in regen_resp.text
    assert "CODE-0008-XY" in regen_resp.text
    assert sec_service.recovery_code_generation_calls == 1

    get_again = client.get("/admin/account")
    assert get_again.status_code == 200
    assert "CODE-0001-XY" not in get_again.text
    assert sec_service.recovery_code_generation_calls == 1
