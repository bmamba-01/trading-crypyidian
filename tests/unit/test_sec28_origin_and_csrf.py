"""Kiểm thử hồi quy SEC-28: kiểm tra Origin/Sec-Fetch-Site và không xoay CSRF qua GET."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Annotated
from uuid import uuid4

from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient

from trading_bot.admin.web_router import _verify_form_csrf
from trading_bot.auth.cookies import SESSION_COOKIE_BASE_NAME
from trading_bot.auth.dependencies import require_csrf
from trading_bot.auth.policy import Principal, Role
from trading_bot.auth.router import router as auth_router
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity


@dataclass
class _StubAuthService:
    csrf_token: str = "csrf-initial-token"
    rotated_count: int = 0

    async def authenticate(self, cookie_value: str | None) -> AuthIdentity:
        if cookie_value != "valid-session-cookie":
            raise AuthenticationFailure(401, "Chưa đăng nhập")
        principal = Principal(
            workspace_id=uuid4(),
            user_id=uuid4(),
            membership_id=uuid4(),
            roles=frozenset({Role.OWNER}),
            session_id=uuid4(),
            mfa_verified_at=datetime.now(UTC),
        )
        return AuthIdentity(email="owner@example.test", principal=principal)

    async def verify_csrf(self, cookie_value: str | None, token: str | None) -> None:
        await self.authenticate(cookie_value)
        if token != self.csrf_token:
            raise AuthenticationFailure(403, "Token CSRF không hợp lệ")

    async def issue_csrf_token(self, cookie_value: str | None) -> str:
        await self.authenticate(cookie_value)
        self.rotated_count += 1
        self.csrf_token = f"csrf-rotated-{self.rotated_count}"
        return self.csrf_token


def _build_test_app() -> tuple[FastAPI, _StubAuthService]:
    app = FastAPI()
    service = _StubAuthService()
    app.state.auth_service = service
    app.state.login_limiter = SimpleNamespace(
        allow=lambda *_a, **_kw: True,
        record_failure=lambda *_a, **_kw: None,
        record_success=lambda *_a, **_kw: None,
    )
    app.state.settings = SimpleNamespace(app_env="local", session_cookie_secure=False)
    app.include_router(auth_router)

    @app.post("/api/v1/test-mutation")
    async def test_mutation(
        identity: Annotated[AuthIdentity, Depends(require_csrf)],
    ) -> dict[str, str]:
        return {"email": identity.email}

    @app.post("/admin/test-form")
    async def test_form(request: Request) -> dict[str, str]:
        await _verify_form_csrf(request, {"csrf_token": service.csrf_token})
        return {"status": "ok"}

    return app, service


def test_get_auth_csrf_rejected_and_post_rotates_token() -> None:
    """GET /api/v1/auth/csrf không được phép; chỉ POST kèm CSRF & same-origin mới xoay token."""
    app, service = _build_test_app()
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE_BASE_NAME, "valid-session-cookie")

    get_resp = client.get("/api/v1/auth/csrf")
    assert get_resp.status_code == 405
    assert service.rotated_count == 0
    assert service.csrf_token == "csrf-initial-token"

    missing_csrf = client.post("/api/v1/auth/csrf")
    assert missing_csrf.status_code == 403
    assert service.rotated_count == 0

    ok_resp = client.post(
        "/api/v1/auth/csrf",
        headers={
            "X-CSRF-Token": "csrf-initial-token",
            "Origin": "http://testserver",
            "Sec-Fetch-Site": "same-origin",
        },
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json() == {"csrf_token": "csrf-rotated-1"}
    assert service.csrf_token == "csrf-rotated-1"


def test_api_and_form_mutations_reject_cross_site_origin_and_fetch_metadata() -> None:
    """Mutation API/Form phải từ chối cross-site Origin hoặc Sec-Fetch-Site khác same-origin."""
    app, service = _build_test_app()
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE_BASE_NAME, "valid-session-cookie")

    bad_headers_list = [
        {"X-CSRF-Token": service.csrf_token, "Sec-Fetch-Site": "cross-site"},
        {"X-CSRF-Token": service.csrf_token, "Sec-Fetch-Site": "same-site"},
        {"X-CSRF-Token": service.csrf_token, "Origin": "https://evil.example"},
        {
            "X-CSRF-Token": service.csrf_token,
            "Origin": "http://testserver",
            "Sec-Fetch-Site": "cross-site",
        },
        {
            "X-CSRF-Token": service.csrf_token,
            "Origin": "null",
            "Sec-Fetch-Site": "cross-site",
        },
    ]
    for headers in bad_headers_list:
        api_resp = client.post("/api/v1/test-mutation", headers=headers)
        assert api_resp.status_code == 403, headers
        form_resp = client.post("/admin/test-form", headers=headers)
        assert form_resp.status_code == 403, headers

    # API mutation phải từ chối `Origin: null`; form HTML chấp nhận vì Chromium gửi `Origin: null`
    # khi trang dùng `Referrer-Policy: no-referrer` (vẫn được bảo vệ bởi CSRF token + SameSite).
    null_origin_api = client.post(
        "/api/v1/test-mutation",
        headers={"X-CSRF-Token": service.csrf_token, "Origin": "null"},
    )
    assert null_origin_api.status_code == 403
    null_origin_form = client.post("/admin/test-form", headers={"Origin": "null"})
    assert null_origin_form.status_code == 200

    # Chấp nhận same-origin đúng (kể cả qua reverse proxy X-Forwarded-Proto/Host)
    ok_api = client.post(
        "/api/v1/test-mutation",
        headers={
            "X-CSRF-Token": service.csrf_token,
            "Origin": "https://admin.crypidian.local",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "admin.crypidian.local",
            "Sec-Fetch-Site": "same-origin",
        },
    )
    assert ok_api.status_code == 200

    ok_form = client.post(
        "/admin/test-form",
        headers={
            "Origin": "http://testserver",
            "Sec-Fetch-Site": "same-origin",
        },
    )
    assert ok_form.status_code == 200


def test_public_login_rejects_cross_site_origin() -> None:
    """POST /api/v1/auth/login từ chối cross-site Origin / Sec-Fetch-Site."""
    app, _ = _build_test_app()
    client = TestClient(app)

    resp = client.post(
        "/api/v1/auth/login",
        json={"workspace_slug": "demo", "email": "a@b.test", "password": "x", "code": "123456"},
        headers={"Origin": "https://attacker.example", "Sec-Fetch-Site": "cross-site"},
    )
    assert resp.status_code == 403
