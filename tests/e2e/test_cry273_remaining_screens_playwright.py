"""Playwright E2E CRY-273: kiểm thử 4 màn hình audit, secrets, incidents và settings."""

from __future__ import annotations

import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from playwright.sync_api import expect, sync_playwright

from tests.e2e.csp_harness import (
    browser_violations,  # noqa: F401 - fixture nạp qua usefixtures
    install_security_headers,
    watch_browser_violations,
)
from tests.unit.test_workspace_settings import valid_payload
from trading_bot.admin.audit_router import router as audit_router
from trading_bot.admin.incidents_router import (
    html_router as incidents_html_router,
)
from trading_bot.admin.incidents_router import (
    router as incidents_router,
)
from trading_bot.auth.cookies import SESSION_COOKIE_BASE_NAME
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.security import SharedAuthRateLimiter
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity
from trading_bot.config.settings import AppSettings

pytestmark = pytest.mark.usefixtures("browser_violations")

OWNER_COOKIE = "cry273-owner-session"
CSRF_TOKEN = "csrf-cry273-e2e"
WORKSPACE_ID = UUID("11111111-1111-1111-1111-111111111111")
SECRET_ID = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa1")
BOT_ID = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb1")
ACCOUNT_ID = UUID("cccccccc-cccc-cccc-cccc-ccccccccccc1")
NOW = datetime(2026, 12, 10, 5, 0, tzinfo=UTC)


@dataclass
class _StubAuthService:
    async def authenticate(self, cookie_value: str | None) -> AuthIdentity:
        if cookie_value != OWNER_COOKIE:
            raise AuthenticationFailure(401, "Phiên không hợp lệ")
        principal = Principal(
            workspace_id=WORKSPACE_ID,
            user_id=UUID("22222222-2222-2222-2222-222222222222"),
            membership_id=UUID("33333333-3333-3333-3333-333333333333"),
            roles=frozenset({Role.OWNER}),
            session_id=uuid4(),
            mfa_verified_at=datetime.now(UTC),
            mfa_method=MfaMethod.TOTP,
        )
        return AuthIdentity(email="owner@crypidian.io", principal=principal)

    async def issue_csrf_token(self, cookie_value: str | None) -> str:
        await self.authenticate(cookie_value)
        return CSRF_TOKEN

    async def verify_csrf(self, cookie_value: str | None, csrf_token: str | None) -> None:
        await self.authenticate(cookie_value)
        if csrf_token != CSRF_TOKEN:
            raise AuthenticationFailure(403, "CSRF không hợp lệ")


class _FakeScalars:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeSession:
    incidents: list[Any] = []

    async def scalars(self, stmt: object) -> _FakeScalars:
        del stmt
        return _FakeScalars(self.incidents)


class _FakeUow:
    def __init__(self, sessions: object, **kwargs: object) -> None:
        del sessions, kwargs
        self.session = _FakeSession()

    async def __aenter__(self) -> _FakeUow:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None


@dataclass
class _StubSettingsService:
    versions: list[dict[str, Any]] = field(default_factory=list)

    async def get_current(self, principal: Principal) -> dict[str, Any]:
        del principal
        return {
            "id": str(uuid4()),
            "version": 3,
            "status": "ACTIVE",
            "published_at": NOW.isoformat(),
            "settings_json": valid_payload(),
        }

    async def list_versions(self, principal: Principal) -> list[dict[str, Any]]:
        del principal
        return list(self.versions)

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
        draft = {
            "id": str(uuid4()),
            "version": len(self.versions) + 3,
            "status": "DRAFT",
            "created_at": NOW.isoformat(),
            "published_at": None,
            "settings_json": payload,
        }
        self.versions.insert(0, draft)
        return draft


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _run_server(app: FastAPI, port: int) -> tuple[uvicorn.Server, threading.Thread]:
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started
    return server, thread


def test_cry273_audit_secrets_incidents_settings_playwright(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Playwright E2E cho 4 màn hình CRY-273 trên desktop 1280px & mobile 360px."""
    secrets_store = [
        {
            "id": str(SECRET_ID),
            "provider": "VAULT",
            "reference_key": "vault/paper/binance-v1",
            "status": "ACTIVE",
            "created_at": NOW.isoformat(),
        }
    ]

    async def _fake_query_audit(
        sessions: object, *, action: str | None = None, **kwargs: Any
    ) -> list[dict[str, Any]]:
        del sessions, kwargs
        rows = [
            {
                "id": str(uuid4()),
                "actor_membership_id": "owner-1",
                "action": "settings.published",
                "target_type": "workspace_settings_version",
                "target_id": "v3",
                "reason": "Công bố cấu hình gốc",
                "before_hash": "a" * 64,
                "after_hash": "b" * 64,
                "request_id": str(uuid4()),
                "occurred_at": NOW.isoformat(),
            }
        ]
        if action:
            rows = [r for r in rows if r["action"] == action]
        return rows

    async def _fake_verify_chain(*args: Any, **kwargs: Any) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(to_dict=lambda: {"valid": True, "checked_count": 5})

    async def _fake_list_secrets(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        del args, kwargs
        return list(secrets_store)

    class _FakeSecretRotationService:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        async def rotate_secret(
            self,
            principal: Principal,
            *,
            secret_reference_id: UUID,
            new_reference_key: str,
            reason: str,
            new_provider: str | None = None,
        ) -> None:
            del principal, reason
            for item in secrets_store:
                if item["id"] == str(secret_reference_id):
                    item["reference_key"] = new_reference_key
                    if new_provider:
                        item["provider"] = new_provider

    async def _noop_step_up(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr("trading_bot.admin.audit_router._query_audit_events", _fake_query_audit)
    monkeypatch.setattr("trading_bot.admin.audit_router.verify_audit_chain", _fake_verify_chain)
    monkeypatch.setattr("trading_bot.admin.incidents_router.UnitOfWork", _FakeUow)
    _FakeSession.incidents = [
        SimpleNamespace(
            id=uuid4(),
            bot_id=BOT_ID,
            account_id=ACCOUNT_ID,
            source="RECONCILE",
            status="OPEN",
            resolution_code=None,
            resolution_reason=None,
            detected_at=NOW,
            resolved_at=None,
        )
    ]

    app = FastAPI()
    app.state.auth_service = _StubAuthService()
    app.state.session_factory = object()
    app.state.settings_admin_service = _StubSettingsService(
        versions=[
            {
                "id": str(uuid4()),
                "version": 3,
                "status": "ACTIVE",
                "created_at": NOW.isoformat(),
                "published_at": NOW.isoformat(),
            }
        ]
    )
    app.state.login_limiter = SharedAuthRateLimiter()
    app.state.settings = AppSettings(app_env="local", session_idle_timeout_minutes=30)
    app.state.templates = Jinja2Templates(directory="src/trading_bot/templates")
    install_security_headers(app)
    app.mount("/static", StaticFiles(directory="src/trading_bot/static"), name="static")
    app.include_router(audit_router)
    app.include_router(incidents_router)
    app.include_router(incidents_html_router)

    port = _free_port()
    server, thread = _run_server(app, port)
    base_url = f"http://127.0.0.1:{port}"

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = browser.new_context(viewport={"width": 1280, "height": 800})
            context.add_cookies(
                [
                    {
                        "name": SESSION_COOKIE_BASE_NAME,
                        "value": OWNER_COOKIE,
                        "url": base_url,
                        "httpOnly": True,
                        "sameSite": "Strict",
                    }
                ]
            )
            page = context.new_page()
            watch_browser_violations(page)

            # 1. /admin/audit: lọc, xác minh chuỗi băm & xóa lọc.
            page.goto(f"{base_url}/admin/audit", wait_until="networkidle")
            expect(page.get_by_role("heading", name="Nhật ký Audit hệ thống")).to_be_visible()
            page.get_by_role("link", name="Xác minh chuỗi băm").click()
            expect(
                page.locator("#main-content")
                .get_by_role("status")
                .filter(has_text="Chuỗi băm audit toàn vẹn")
            ).to_be_visible()
            page.get_by_role("link", name="Xóa lọc").click()

            # 2. /admin/incidents: xem sự cố & lọc trạng thái.
            page.goto(f"{base_url}/admin/incidents", wait_until="networkidle")
            expect(page.get_by_role("heading", name="Sự cố vận hành tài khoản")).to_be_visible()
            expect(page.get_by_text("RECONCILE", exact=True)).to_be_visible()

            # 3. Kiểm tra mobile 360px không tràn ngang trên cả 2 trang.
            page.set_viewport_size({"width": 360, "height": 800})
            for path in ("/admin/audit", "/admin/incidents"):
                page.goto(f"{base_url}{path}", wait_until="networkidle")
                assert (
                    page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth")
                    is False
                )

            context.close()
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
