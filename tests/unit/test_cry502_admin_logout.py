"""Kiểm thử đơn vị CRY-502: nút Đăng xuất, link Tài khoản trên topbar và POST /admin/logout."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

from trading_bot.admin.web_router import issue_admin_csrf_token
from trading_bot.admin.web_router import router as admin_web_router
from trading_bot.auth.cookies import SESSION_COOKIE_BASE_NAME
from trading_bot.auth.policy import Principal, Role
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity


@dataclass
class _StubLogoutAuthService:
    csrf_token: str = "logout-csrf-token"
    logged_out_cookies: list[str | None] | None = None
    revoked: bool = False

    def __post_init__(self) -> None:
        if self.logged_out_cookies is None:
            self.logged_out_cookies = []

    async def authenticate(self, cookie_value: str | None) -> AuthIdentity:
        if self.revoked or cookie_value != "valid-session-cookie":
            raise AuthenticationFailure(401, "Phiên đăng nhập không hợp lệ")
        principal = Principal(
            workspace_id=uuid4(),
            user_id=uuid4(),
            membership_id=uuid4(),
            roles=frozenset({Role.ANALYST_REVIEWER}),
            session_id=uuid4(),
            mfa_verified_at=datetime.now(UTC),
        )
        return AuthIdentity(email="reviewer@example.test", principal=principal)

    async def issue_csrf_token(self, cookie_value: str | None) -> str:
        await self.authenticate(cookie_value)
        return self.csrf_token

    async def verify_csrf(self, cookie_value: str | None, csrf_token: str | None) -> None:
        await self.authenticate(cookie_value)
        if csrf_token != self.csrf_token:
            raise AuthenticationFailure(403, "Mã CSRF không hợp lệ")

    async def logout(self, cookie_value: str | None) -> None:
        if self.logged_out_cookies is not None:
            self.logged_out_cookies.append(cookie_value)
        self.revoked = True


def _build_app() -> tuple[FastAPI, _StubLogoutAuthService]:
    app = FastAPI()
    service = _StubLogoutAuthService()
    app.state.auth_service = service
    app.state.templates = Jinja2Templates(directory="src/trading_bot/templates")
    app.state.settings = SimpleNamespace(app_env="local", session_cookie_secure=False)
    app.include_router(admin_web_router)

    @app.get("/admin/test-shell")
    async def test_shell() -> dict[str, str]:
        return {"status": "ok"}

    return app, service


def test_admin_logout_requires_valid_csrf_and_revokes_session() -> None:
    """POST /admin/logout phải kiểm tra CSRF, gọi logout(), xóa cookie và trả 303."""
    app, service = _build_app()
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE_BASE_NAME, "valid-session-cookie")

    bad_resp = client.post(
        "/admin/logout",
        data={"csrf_token": "wrong-token"},
        follow_redirects=False,
    )
    assert bad_resp.status_code == 403
    assert service.revoked is False

    ok_resp = client.post(
        "/admin/logout",
        data={"csrf_token": service.csrf_token},
        follow_redirects=False,
    )
    assert ok_resp.status_code == 303
    assert ok_resp.headers["location"] == "/admin/login"
    assert ok_resp.headers["cache-control"] == "no-store"
    assert service.revoked is True
    assert service.logged_out_cookies == ["valid-session-cookie"]
    set_cookie_header = ok_resp.headers.get("set-cookie", "")
    assert SESSION_COOKIE_BASE_NAME in set_cookie_header
    assert "Max-Age=0" in set_cookie_header


def test_admin_logout_requires_authenticated_session() -> None:
    """POST /admin/logout không có session cookie hợp lệ phải trả 401 hoặc redirect login."""
    app, _ = _build_app()
    client = TestClient(app)
    resp = client.post(
        "/admin/logout",
        data={"csrf_token": "any"},
        follow_redirects=False,
    )
    assert resp.status_code in (303, 401)


async def test_issue_admin_csrf_token_returns_empty_without_auth_service() -> None:
    """Helper issue_admin_csrf_token trả chuỗi rỗng an toàn khi stub test thiếu auth_service."""
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(settings=SimpleNamespace(app_env="local"))),
        cookies={},
    )
    assert await issue_admin_csrf_token(request) == ""  # type: ignore[arg-type]
