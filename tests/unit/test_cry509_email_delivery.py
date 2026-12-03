"""Kiểm thử đơn vị CRY-509: gửi email SMTP (Gmail STARTTLS), fallback & tích hợp /admin/members."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid4

from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

from trading_bot.admin.members_web_router import router as members_web_router
from trading_bot.auth.cookies import SESSION_COOKIE_BASE_NAME
from trading_bot.auth.email_delivery import (
    AuthEmailService,
    SmtpEmailSender,
    resolve_smtp_password,
)
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity
from trading_bot.auth.shared_limiter import SharedAuthRateLimiter
from trading_bot.config.settings import AppSettings
from trading_bot.observability.redaction import contains_secret_canary, redact_value

WORKSPACE_ID = UUID("11111111-1111-1111-1111-111111111111")
MEMBER_ID = UUID("44444444-4444-4444-4444-444444444444")


@dataclass
class _RecordingSender:
    sent_messages: list[dict[str, str]] = field(default_factory=list)
    fail_with: Exception | None = None

    async def send_email(self, *, to_email: str, subject: str, body_text: str) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.sent_messages.append({"to": to_email, "subject": subject, "body": body_text})


@dataclass
class _StubAuthService:
    csrf_token: str = "cry509-csrf"

    async def authenticate(self, cookie_value: str | None) -> AuthIdentity:
        if cookie_value != "valid-cookie":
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
        return AuthIdentity(email="leecris241@gmail.com", principal=principal)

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
                "active_sessions": 1,
                "created_at_text": "03/12 10:00",
            }
        ]
        return members, []

    async def create_invitation(
        self,
        principal: Principal,
        *,
        email: str,
        role: Role,
        expires_hours: int,
        reason: str,
    ) -> str:
        del principal, email, role, expires_hours, reason
        return "invite-tok-509"


@dataclass
class _StubPasswordResetService:
    async def issue_reset_token(
        self,
        principal: Principal,
        *,
        target_membership_id: UUID,
        current_password: str,
        reason: str,
    ) -> dict[str, object]:
        del target_membership_id, current_password, reason
        reset_path = f"/admin/reset-password?workspace={principal.workspace_id}&token=reset-tok-509"
        return {
            "reset_token": "reset-tok-509",
            "expires_at": "2026-12-03T18:00:00+00:00",
            "reset_path": reset_path,
            "target_email": "operator@crypidian.io",
        }


def _build_client(sender: _RecordingSender | None) -> TestClient:
    app = FastAPI()
    app.state.auth_service = _StubAuthService()
    app.state.member_admin_web_service = _StubMemberWebService()
    app.state.password_reset_service = _StubPasswordResetService()
    app.state.auth_email_service = AuthEmailService(
        sender=sender,
        public_base_url="https://admin.crypidian.local",
    )
    app.state.login_limiter = SharedAuthRateLimiter()
    app.state.settings = AppSettings(app_env="local", auth_test_totp_enabled=False, _env_file=None)
    app.state.templates = Jinja2Templates(directory="src/trading_bot/templates")
    app.include_router(members_web_router)
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE_BASE_NAME, "valid-cookie")
    return client


def test_smtp_email_sender_uses_starttls_and_sanitizes_headers() -> None:
    """SmtpEmailSender kết nối STARTTLS, đăng nhập và loại bỏ CR/LF khỏi header."""
    sender = SmtpEmailSender(
        host="smtp.gmail.com",
        port=587,
        username="leecris241@gmail.com",
        password="app-pass-16-chars",
        from_email="leecris241@gmail.com",
        from_name="Crypidian Admin",
        use_tls=True,
    )
    smtp_instance = MagicMock()
    smtp_cm = MagicMock()
    smtp_cm.__enter__.return_value = smtp_instance
    smtp_cm.__exit__.return_value = False

    with patch("trading_bot.auth.email_delivery.smtplib.SMTP", return_value=smtp_cm) as smtp_cls:
        asyncio.run(
            sender.send_email(
                to_email="member@example.com\r\nBcc: evil@example.com",
                subject="Test\nHeader",
                body_text="Nội dung thử",
            )
        )

    smtp_cls.assert_called_once_with("smtp.gmail.com", 587, timeout=10.0)
    smtp_instance.starttls.assert_called_once()
    smtp_instance.login.assert_called_once_with("leecris241@gmail.com", "app-pass-16-chars")
    sent_msg = smtp_instance.send_message.call_args.args[0]
    assert "\r" not in sent_msg["Subject"]
    assert "\n" not in sent_msg["Subject"]
    assert "\r" not in sent_msg["To"]
    assert "\n" not in sent_msg["To"]


def test_resolve_smtp_password_prefers_file(tmp_path: Path) -> None:
    """Ưu tiên đọc mật khẩu SMTP từ file nếu tồn tại."""
    secret_file = tmp_path / "smtp_pass.txt"
    secret_file.write_text("  abcd efgh ijkl mnop \n", encoding="utf-8")
    assert resolve_smtp_password(password="fallback", password_file=secret_file) == (
        "abcd efgh ijkl mnop"
    )
    assert resolve_smtp_password(password=" direct-pass ", password_file=None) == "direct-pass"


def test_members_invite_and_reset_send_email_and_fallback_cleanly() -> None:
    """Khi bật SMTP sẽ gửi email kèm URL đầy đủ; khi tắt SMTP vẫn hiển thị link 1 lần."""
    sender = _RecordingSender()
    client = _build_client(sender)

    invite_resp = client.post(
        "/admin/members/invitations",
        data={
            "csrf_token": "cry509-csrf",
            "email": "newop@crypidian.io",
            "role": "operator",
            "expires_hours": "24",
            "reason": "Nhân sự mới",
        },
    )
    assert invite_resp.status_code == 200
    assert "Đã gửi email lời mời tới newop@crypidian.io" in invite_resp.text
    assert len(sender.sent_messages) == 1
    assert "https://admin.crypidian.local/admin/invite" in sender.sent_messages[0]["body"]

    reset_resp = client.post(
        f"/admin/members/{MEMBER_ID}/password-reset-token",
        data={
            "csrf_token": "cry509-csrf",
            "current_password": "OwnerStrong#2026",
            "reason": "Quên mật khẩu",
        },
    )
    assert reset_resp.status_code == 200
    assert "Đã gửi email đặt lại mật khẩu tới operator@crypidian.io" in reset_resp.text
    assert len(sender.sent_messages) == 2
    assert "https://admin.crypidian.local/admin/reset-password" in sender.sent_messages[1]["body"]

    # Khi SMTP chưa bật hoặc lỗi, không crash mà fallback hiển thị link 1 lần.
    fallback_client = _build_client(None)
    fallback_resp = fallback_client.post(
        "/admin/members/invitations",
        data={
            "csrf_token": "cry509-csrf",
            "email": "manual@crypidian.io",
            "role": "operator",
            "expires_hours": "24",
            "reason": "Fallback thủ công",
        },
    )
    assert fallback_resp.status_code == 200
    assert "SMTP chưa được bật" in fallback_resp.text
    assert 'id="created-invite-url"' in fallback_resp.text


def test_smtp_error_degrades_gracefully_and_redacts_secrets() -> None:
    """Lỗi SMTP không làm vỡ UI và mật khẩu SMTP luôn bị che khỏi log."""
    broken_sender = _RecordingSender(fail_with=OSError("Connection refused"))
    client = _build_client(broken_sender)
    resp = client.post(
        f"/admin/members/{MEMBER_ID}/password-reset-token",
        data={
            "csrf_token": "cry509-csrf",
            "current_password": "OwnerStrong#2026",
            "reason": "Kiểm tra fallback lỗi SMTP",
        },
    )
    assert resp.status_code == 200
    assert "Không gửi được email tới operator@crypidian.io" in resp.text
    assert 'id="created-reset-url"' in resp.text

    redacted = redact_value(
        {
            "smtp_username": "leecris241@gmail.com",
            "smtp_password": "app-secret-password-16",
            "reset_token": "reset-tok-509",
        }
    )
    assert not contains_secret_canary(redacted, ("app-secret-password-16", "reset-tok-509"))
