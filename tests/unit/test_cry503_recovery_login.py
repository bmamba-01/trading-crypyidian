"""Kiểm thử đơn vị CRY-503: đăng nhập khôi phục bằng recovery code trên Admin Web."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

from trading_bot.admin.web_router import LOGIN_CSRF_COOKIE
from trading_bot.admin.web_router import router as admin_web_router
from trading_bot.auth.cookies import SESSION_COOKIE_BASE_NAME
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.security import SharedAuthRateLimiter
from trading_bot.auth.service import AuthenticationFailure, LoginResult


@dataclass
class _StubAccountSecurityService:
    valid_codes: set[str] = field(default_factory=lambda: {"ABCD-EFGH-JK"})
    used_codes: set[str] = field(default_factory=set)

    async def recovery_login(
        self,
        *,
        workspace_slug: str,
        email: str,
        password: str,
        recovery_code: str,
    ) -> LoginResult:
        normalized = recovery_code.strip().upper()
        if (
            workspace_slug != "crypidian-local"
            or email != "owner@example.test"
            or password != "correct-password-14"
            or normalized not in self.valid_codes
            or normalized in self.used_codes
        ):
            raise AuthenticationFailure(401, "Mã khôi phục không hợp lệ")
        self.used_codes.add(normalized)
        wid = uuid4()
        principal = Principal(
            workspace_id=wid,
            user_id=uuid4(),
            membership_id=uuid4(),
            roles=frozenset({Role.OWNER}),
            session_id=uuid4(),
            mfa_verified_at=datetime.now(UTC),
            mfa_method=MfaMethod.TOTP,
        )
        return LoginResult(
            email=email,
            principal=principal,
            cookie_value=f"{wid}:recovery-session-token",
            csrf_token="recovery-csrf-token",
        )


def _build_app() -> tuple[FastAPI, _StubAccountSecurityService]:
    app = FastAPI()
    security_service = _StubAccountSecurityService()
    app.state.account_security_service = security_service
    app.state.login_limiter = SharedAuthRateLimiter()
    app.state.templates = Jinja2Templates(directory="src/trading_bot/templates")
    app.state.settings = SimpleNamespace(
        app_env="local",
        session_cookie_secure=False,
        auth_test_totp_enabled=False,
    )
    app.include_router(admin_web_router)
    return app, security_service


def test_login_page_links_to_recovery_login_and_get_recovery_sets_csrf() -> None:
    """Trang /admin/login có liên kết tới /admin/recovery-login; GET trả cookie login CSRF."""
    app, _ = _build_app()
    client = TestClient(app)

    login_resp = client.get("/admin/login")
    assert login_resp.status_code == 200
    assert 'href="/admin/recovery-login"' in login_resp.text

    rec_resp = client.get("/admin/recovery-login")
    assert rec_resp.status_code == 200
    assert rec_resp.headers["cache-control"] == "no-store"
    assert rec_resp.headers["referrer-policy"] == "no-referrer"
    assert LOGIN_CSRF_COOKIE in rec_resp.cookies


def test_recovery_login_rejects_bad_csrf_consumes_code_once_and_rate_limits() -> None:
    """POST /admin/recovery-login kiểm CSRF 403, dùng mã 1 lần 303, tái sử dụng 401 và 429."""
    app, service = _build_app()
    client = TestClient(app)

    page = client.get("/admin/recovery-login")
    csrf_cookie = page.cookies.get(LOGIN_CSRF_COOKIE)
    assert csrf_cookie

    bad_csrf = client.post(
        "/admin/recovery-login",
        data={
            "csrf_token": "wrong",
            "workspace_slug": "crypidian-local",
            "email": "owner@example.test",
            "password": "correct-password-14",
            "recovery_code": "ABCD-EFGH-JK",
        },
        follow_redirects=False,
    )
    assert bad_csrf.status_code == 403

    page_ok = client.get("/admin/recovery-login")
    csrf_ok = page_ok.cookies.get(LOGIN_CSRF_COOKIE)
    assert csrf_ok
    ok_resp = client.post(
        "/admin/recovery-login",
        data={
            "csrf_token": csrf_ok,
            "workspace_slug": "crypidian-local",
            "email": "owner@example.test",
            "password": "correct-password-14",
            "recovery_code": "ABCD-EFGH-JK",
        },
        follow_redirects=False,
    )
    assert ok_resp.status_code == 303
    assert ok_resp.headers["location"] == "/admin/account?recovery_notice=1"
    assert SESSION_COOKIE_BASE_NAME in ok_resp.cookies
    assert "ABCD-EFGH-JK" in service.used_codes

    # Tái sử dụng mã đã tiêu thụ phải bị từ chối 401.
    page2 = client.get("/admin/recovery-login")
    csrf2 = page2.cookies.get(LOGIN_CSRF_COOKIE)
    reuse_resp = client.post(
        "/admin/recovery-login",
        data={
            "csrf_token": csrf2,
            "workspace_slug": "crypidian-local",
            "email": "owner@example.test",
            "password": "correct-password-14",
            "recovery_code": "ABCD-EFGH-JK",
        },
        follow_redirects=False,
    )
    assert reuse_resp.status_code == 401

    # Vượt giới hạn thử sai trả 429.
    class _BlockedLimiter:
        def allow(self, *_a: object, **_kw: object) -> bool:
            return False

    app.state.login_limiter = _BlockedLimiter()
    page3 = client.get("/admin/recovery-login")
    csrf3 = page3.cookies.get(LOGIN_CSRF_COOKIE)
    throttled = client.post(
        "/admin/recovery-login",
        data={
            "csrf_token": csrf3,
            "workspace_slug": "crypidian-local",
            "email": "owner@example.test",
            "password": "correct-password-14",
            "recovery_code": "ABCD-EFGH-JK",
        },
        follow_redirects=False,
    )
    assert throttled.status_code == 429
