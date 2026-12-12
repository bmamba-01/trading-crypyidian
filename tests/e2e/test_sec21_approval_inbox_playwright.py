"""Playwright E2E cho SEC-21/Task3 (CRY-472): hộp thư phê duyệt độc lập trên trình duyệt thật."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from playwright.sync_api import Page, sync_playwright

from tests.e2e.csp_harness import (
    browser_violations,  # noqa: F401 - fixture nạp qua usefixtures
    install_security_headers,
    watch_browser_violations,
)
from trading_bot.admin.approval_router import api_router as approval_api_router
from trading_bot.admin.approval_router import html_router as approval_html_router
from trading_bot.admin.approval_service import ApprovalRequestSnapshot
from trading_bot.auth.cookies import SESSION_COOKIE_BASE_NAME
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.router import router as auth_router
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity
from trading_bot.config.settings import AppSettings
from trading_bot.domain.approvals import ApprovalDecision, ApprovalStatus

pytestmark = pytest.mark.usefixtures("browser_violations")

WORKSPACE_ID = UUID("5a1e2c3b-0a9f-4e8d-9c7b-6a5f4e3d2c1b")
MAKER_COOKIE = "maker-session-cookie"
CHECKER_COOKIE = "checker-session-cookie"
CSRF_TOKEN = "csrf-sec21-inbox-e2e"


class _StubAuthService:
    def __init__(self) -> None:
        now = datetime.now(UTC)
        self.maker = AuthIdentity(
            principal=Principal(
                user_id=UUID(int=11),
                membership_id=UUID(int=21),
                workspace_id=WORKSPACE_ID,
                roles=frozenset({Role.STRATEGY_ADMIN}),
                mfa_verified_at=now,
                mfa_method=MfaMethod.TOTP,
                session_id=uuid4(),
            ),
            email="maker@crypidian.io",
        )
        self.checker = AuthIdentity(
            principal=Principal(
                user_id=UUID(int=12),
                membership_id=UUID(int=22),
                workspace_id=WORKSPACE_ID,
                roles=frozenset({Role.OWNER}),
                mfa_verified_at=now,
                mfa_method=MfaMethod.TOTP,
                session_id=uuid4(),
            ),
            email="checker@crypidian.io",
        )

    async def authenticate(self, cookie_value: str | None) -> AuthIdentity:
        if cookie_value == MAKER_COOKIE:
            return self.maker
        if cookie_value == CHECKER_COOKIE:
            return self.checker
        raise AuthenticationFailure(401, "Chưa đăng nhập.")

    async def issue_csrf_token(self, cookie_value: str | None) -> str:
        await self.authenticate(cookie_value)
        return CSRF_TOKEN

    async def verify_csrf(self, cookie_value: str | None, token: str | None) -> None:
        await self.authenticate(cookie_value)
        if token != CSRF_TOKEN:
            raise AuthenticationFailure(403, "Token CSRF không hợp lệ.")


class _StubChallengeService:
    def __init__(self) -> None:
        self.created: list[UUID] = []

    async def create_challenge(
        self, principal: Principal, *, action: str, payload: Any, ttl_seconds: int = 300
    ) -> Any:
        del principal, action, payload, ttl_seconds
        cid = uuid4()
        self.created.append(cid)
        now = datetime.now(UTC)
        return type(
            "ChallengeCreated",
            (),
            {
                "challenge_id": cid,
                "action": "settings.publish",
                "payload_hash": "b" * 64,
                "created_at": now,
                "expires_at": now + timedelta(minutes=5),
                "max_attempts": 5,
                "remaining_attempts": 5,
                "status": "PENDING",
            },
        )()


class _InMemoryApprovalService:
    def __init__(self, auth: _StubAuthService) -> None:
        self.auth = auth
        now = datetime.now(UTC)
        maker_p = auth.maker.principal
        self.req_pending_approve = ApprovalRequestSnapshot(
            id=UUID("11111111-1111-1111-1111-111111111111"),
            workspace_id=WORKSPACE_ID,
            action="settings.publish",
            environment="PAPER",
            subject_type="workspace_settings_version",
            subject_id=uuid4(),
            subject_version_id=None,
            base_version_id=None,
            expected_revision=3,
            canonical_payload={"payload": {"max_leverage": 8, "api_secret": "[REDACTED]"}},
            payload_hash="c" * 64,
            schema_version=1,
            required_approvals=1,
            requested_by=maker_p.membership_id,
            requested_by_user_id=maker_p.user_id,
            decided_by=None,
            decided_by_user_id=None,
            status=ApprovalStatus.PENDING.value,
            reason="Nâng đòn bẩy duyệt bởi checker",
            decision_reason=None,
            created_at=now,
            decided_at=None,
            expires_at=now + timedelta(hours=24),
            consumed_at=None,
        )
        self.req_pending_cancel = ApprovalRequestSnapshot(
            id=UUID("22222222-2222-2222-2222-222222222222"),
            workspace_id=WORKSPACE_ID,
            action="settings.publish",
            environment="PAPER",
            subject_type="workspace_settings_version",
            subject_id=uuid4(),
            subject_version_id=None,
            base_version_id=None,
            expected_revision=4,
            canonical_payload={"payload": {"max_leverage": 6}},
            payload_hash="d" * 64,
            schema_version=1,
            required_approvals=1,
            requested_by=maker_p.membership_id,
            requested_by_user_id=maker_p.user_id,
            decided_by=None,
            decided_by_user_id=None,
            status=ApprovalStatus.PENDING.value,
            reason="Đề xuất để maker tự hủy",
            decision_reason=None,
            created_at=now - timedelta(minutes=5),
            decided_at=None,
            expires_at=now + timedelta(hours=24),
            consumed_at=None,
        )
        self.req_stale = ApprovalRequestSnapshot(
            id=UUID("33333333-3333-3333-3333-333333333333"),
            workspace_id=WORKSPACE_ID,
            action="settings.publish",
            environment="PAPER",
            subject_type="workspace_settings_version",
            subject_id=uuid4(),
            subject_version_id=None,
            base_version_id=None,
            expected_revision=1,
            canonical_payload={"payload": {"max_leverage": 5}},
            payload_hash="e" * 64,
            schema_version=1,
            required_approvals=1,
            requested_by=maker_p.membership_id,
            requested_by_user_id=maker_p.user_id,
            decided_by=None,
            decided_by_user_id=None,
            status=ApprovalStatus.STALE.value,
            reason="Phiên bản cũ đã lệch",
            decision_reason="Target revision changed",
            created_at=now - timedelta(minutes=10),
            decided_at=None,
            expires_at=now + timedelta(hours=24),
            consumed_at=None,
        )
        self.records: dict[UUID, ApprovalRequestSnapshot] = {
            self.req_pending_approve.id: self.req_pending_approve,
            self.req_pending_cancel.id: self.req_pending_cancel,
            self.req_stale.id: self.req_stale,
        }

    async def decide_request(
        self,
        actor: Principal,
        approval_id: UUID,
        decision: ApprovalDecision,
        reason: str,
        *,
        challenge_id: UUID | None = None,
        step_up: Any = None,
    ) -> ApprovalRequestSnapshot:
        del challenge_id
        assert step_up is not None
        assert step_up.code == "654321"
        rec = self.records[approval_id]
        next_status = (
            ApprovalStatus.APPROVED.value
            if decision is ApprovalDecision.APPROVE
            else ApprovalStatus.REJECTED.value
        )
        updated = replace(
            rec,
            status=next_status,
            decided_by=actor.membership_id,
            decided_by_user_id=actor.user_id,
            decision_reason=reason,
            decided_at=datetime.now(UTC),
        )
        self.records[approval_id] = updated
        return updated

    async def cancel_request(
        self, actor: Principal, approval_id: UUID, reason: str
    ) -> ApprovalRequestSnapshot:
        del actor
        rec = self.records[approval_id]
        updated = replace(
            rec,
            status=ApprovalStatus.CANCELLED.value,
            decision_reason=reason,
        )
        self.records[approval_id] = updated
        return updated


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _start_server(app: FastAPI) -> Iterator[str]:
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=3.0)


def test_sec21_approval_inbox_playwright(monkeypatch: Any) -> None:
    app = FastAPI()
    app.state.settings = AppSettings(app_env="test")
    auth = _StubAuthService()
    approval_svc = _InMemoryApprovalService(auth)
    app.state.auth_service = auth
    app.state.approval_service = approval_svc
    app.state.action_challenge_service = _StubChallengeService()
    app.state.session_factory = object()
    app.state.templates = Jinja2Templates(directory="src/trading_bot/templates")
    app.mount("/static", StaticFiles(directory="src/trading_bot/static"), name="static")
    install_security_headers(app)
    app.include_router(auth_router)
    app.include_router(approval_api_router)
    app.include_router(approval_html_router)

    async def _fake_list_inbox(
        sessions: Any,
        principal: Principal,
        *,
        status: str | None = None,
        action: str | None = None,
        subject_type: str | None = None,
        bot_id: UUID | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[Any], int]:
        del sessions, principal, action, bot_id
        rows = list(approval_svc.records.values())
        if status:
            rows = [r for r in rows if r.status == status]
        if subject_type:
            rows = [r for r in rows if r.subject_type == subject_type]
        return rows[offset : offset + limit], len(rows)

    class _FakeUnit:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            del args, kwargs
            self.session = object()

        async def __aenter__(self) -> _FakeUnit:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

    class _FakeRepo:
        def __init__(self, unit: Any) -> None:
            del unit

        async def get_by_id(self, *, workspace_id: UUID, approval_id: UUID) -> Any:
            rec = approval_svc.records.get(approval_id)
            if rec is None or rec.workspace_id != workspace_id:
                return None
            return rec

    monkeypatch.setattr("trading_bot.admin.approval_router._list_inbox", _fake_list_inbox)
    monkeypatch.setattr("trading_bot.admin.approval_router.UnitOfWork", _FakeUnit)
    monkeypatch.setattr("trading_bot.admin.approval_router.ApprovalRequestRepository", _FakeRepo)

    server_gen = _start_server(app)
    base_url = next(server_gen)
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            page: Page = context.new_page()
            watch_browser_violations(page)

            # 1. Maker vào inbox: xem PENDING/STALE, không có nút tự duyệt, thấy payload đã redact
            context.add_cookies(
                [
                    {
                        "name": SESSION_COOKIE_BASE_NAME,
                        "value": MAKER_COOKIE,
                        "url": base_url,
                    }
                ]
            )
            page.goto(f"{base_url}/admin/approvals", wait_until="networkidle")
            assert page.locator('[data-status-badge="STALE"]').is_visible()
            page.goto(
                f"{base_url}/admin/approvals?status=&subject_type=&selected_id=",
                wait_until="networkidle",
            )
            assert page.locator('[data-status-badge="STALE"]').is_visible()
            assert page.locator("#maker-self-approval-notice").is_visible()
            assert page.locator("#btn-approve-request").count() == 0
            assert "[REDACTED]" in page.locator("#detail-canonical-payload").inner_text()

            # 2. Maker cancel request thứ 2
            page.goto(
                f"{base_url}/admin/approvals?selected_id={approval_svc.req_pending_cancel.id}",
                wait_until="networkidle",
            )
            page.fill("#cancel-reason", "Hủy đề xuất cũ")
            with page.expect_navigation(wait_until="networkidle"):
                page.click("#btn-cancel-request")
            assert (
                approval_svc.records[approval_svc.req_pending_cancel.id].status
                == ApprovalStatus.CANCELLED.value
            )
            assert page.locator('[data-status-badge="CANCELLED"]').is_visible()

            # 3. Checker độc lập mở request PENDING và duyệt qua step-up SEC-20
            context.add_cookies(
                [
                    {
                        "name": SESSION_COOKIE_BASE_NAME,
                        "value": CHECKER_COOKIE,
                        "url": base_url,
                    }
                ]
            )
            page.goto(
                f"{base_url}/admin/approvals?selected_id={approval_svc.req_pending_approve.id}",
                wait_until="networkidle",
            )
            assert page.locator("#btn-approve-request").is_visible()
            page.fill("#decision-reason", "Đã rà soát rủi ro đạt")
            page.fill("#decision-totp-code", "654321")
            with page.expect_navigation(wait_until="networkidle"):
                page.click("#btn-approve-request")
            assert (
                approval_svc.records[approval_svc.req_pending_approve.id].status
                == ApprovalStatus.APPROVED.value
            )

            # 4. Cross-workspace / unknown ID -> 404
            cross_resp = context.request.get(f"{base_url}/api/v1/approvals/{uuid4()}")
            assert cross_resp.status == 404

            browser.close()
    finally:
        try:
            next(server_gen)
        except StopIteration:
            pass
