"""Dịch vụ gửi email SMTP (hỗ trợ Gmail STARTTLS) cho lời mời, reset mật khẩu & bảo mật."""

from __future__ import annotations

import asyncio
import logging
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path
from typing import Protocol

logger = logging.getLogger(__name__)


def _sanitize_header(value: str) -> str:
    """Loại bỏ ký tự xuống dòng để chống SMTP header injection."""
    return value.replace("\r", " ").replace("\n", " ").strip()


def resolve_smtp_password(*, password: str = "", password_file: Path | None = None) -> str:
    """Đọc mật khẩu SMTP từ file (nếu có) hoặc chuỗi cấu hình."""
    if password_file is not None and password_file.exists():
        return password_file.read_text(encoding="utf-8").strip()
    return password.strip()


class EmailSender(Protocol):
    """Giao diện trừu tượng gửi email bất đồng bộ."""

    async def send_email(self, *, to_email: str, subject: str, body_text: str) -> None:
        """Gửi một email văn bản thuần tới ``to_email``."""


@dataclass(frozen=True)
class EmailDeliveryResult:
    """Kết quả gửi email an toàn, không chứa token hoặc mật khẩu."""

    sent: bool
    configured: bool
    recipient: str
    detail: str


@dataclass(frozen=True)
class SmtpEmailSender:
    """Trình gửi email qua SMTP dùng thư viện chuẩn (hỗ trợ Gmail STARTTLS 587 hoặc SSL 465)."""

    host: str
    port: int
    username: str
    password: str
    from_email: str
    from_name: str = "Crypidian Admin"
    use_tls: bool = True
    timeout_seconds: float = 10.0

    def _send_sync(self, *, to_email: str, subject: str, body_text: str) -> None:
        clean_to = _sanitize_header(to_email)
        clean_subject = _sanitize_header(subject)
        clean_from = _sanitize_header(self.from_email or self.username)
        clean_name = _sanitize_header(self.from_name)

        message = EmailMessage()
        message["From"] = formataddr((clean_name, clean_from)) if clean_name else clean_from
        message["To"] = clean_to
        message["Subject"] = clean_subject
        message.set_content(body_text, subtype="plain", charset="utf-8")

        context = ssl.create_default_context()
        if self.use_tls and self.port == 465:
            with smtplib.SMTP_SSL(
                self.host,
                self.port,
                timeout=self.timeout_seconds,
                context=context,
            ) as client:
                if self.username:
                    client.login(self.username, self.password)
                client.send_message(message)
            return

        with smtplib.SMTP(self.host, self.port, timeout=self.timeout_seconds) as client:
            client.ehlo()
            if self.use_tls:
                client.starttls(context=context)
                client.ehlo()
            if self.username:
                client.login(self.username, self.password)
            client.send_message(message)

    async def send_email(self, *, to_email: str, subject: str, body_text: str) -> None:
        """Gửi email bất đồng bộ trên thread pool để không chặn event loop."""
        await asyncio.to_thread(
            self._send_sync,
            to_email=to_email,
            subject=subject,
            body_text=body_text,
        )


@dataclass(frozen=True)
class AuthEmailService:
    """Điều phối gửi email lời mời, đặt lại mật khẩu và cảnh báo bảo mật (fallback an toàn)."""

    sender: EmailSender | None
    public_base_url: str = ""

    @property
    def is_configured(self) -> bool:
        """Cho biết hệ thống đã bật kênh gửi email hay chưa."""
        return self.sender is not None

    def _build_url(self, relative_path: str) -> str:
        base = self.public_base_url.strip().rstrip("/")
        if not base:
            return relative_path
        path = relative_path if relative_path.startswith("/") else f"/{relative_path}"
        return f"{base}{path}"

    async def _deliver(
        self,
        *,
        to_email: str,
        subject: str,
        body_text: str,
        success_detail: str,
    ) -> EmailDeliveryResult:
        clean_recipient = _sanitize_header(to_email)
        if self.sender is None:
            return EmailDeliveryResult(
                sent=False,
                configured=False,
                recipient=clean_recipient,
                detail=(
                    "SMTP chưa được bật — hãy sao chép liên kết một lần bên dưới để gửi thủ công."
                ),
            )
        try:
            await self.sender.send_email(
                to_email=clean_recipient,
                subject=subject,
                body_text=body_text,
            )
        except Exception as exc:
            logger.warning(
                "auth_email_delivery_failed",
                extra={
                    "recipient_domain": clean_recipient.split("@")[-1]
                    if "@" in clean_recipient
                    else "unknown",
                    "error_type": type(exc).__name__,
                },
            )
            return EmailDeliveryResult(
                sent=False,
                configured=True,
                recipient=clean_recipient,
                detail=(
                    f"Không gửi được email tới {clean_recipient} ({type(exc).__name__}); "
                    "hãy dùng liên kết một lần bên dưới."
                ),
            )

        logger.info(
            "auth_email_delivery_sent",
            extra={
                "recipient_domain": clean_recipient.split("@")[-1]
                if "@" in clean_recipient
                else "unknown",
            },
        )
        return EmailDeliveryResult(
            sent=True,
            configured=True,
            recipient=clean_recipient,
            detail=success_detail,
        )

    async def send_invitation_email(
        self,
        to_email: str,
        *,
        invite_path: str,
        role_label: str,
        expires_hours: int,
        invited_by_email: str,
    ) -> EmailDeliveryResult:
        """Gửi email lời mời kích hoạt tài khoản và cài đặt 2FA."""
        invite_url = self._build_url(invite_path)
        body = (
            "Xin chào,\n\n"
            f"Owner ({invited_by_email}) đã mời bạn tham gia Crypidian Admin Web "
            f"với vai trò: {role_label}.\n\n"
            f"Liên kết kích hoạt (chỉ dùng 1 lần, hiệu lực {expires_hours} giờ):\n"
            f"{invite_url}\n\n"
            "Khi mở liên kết, bạn sẽ tự đặt mật khẩu (>= 14 ký tự) và quét mã QR 2FA.\n"
            "Nếu bạn không mong đợi lời mời này, vui lòng bỏ qua email.\n"
        )
        return await self._deliver(
            to_email=to_email,
            subject="[Crypidian] Lời mời kích hoạt tài khoản Admin Web",
            body_text=body,
            success_detail=f"Đã gửi email lời mời tới {to_email}.",
        )

    async def send_password_reset_email(
        self,
        to_email: str,
        *,
        reset_path: str,
        expires_at_text: str,
        issued_by_email: str,
    ) -> EmailDeliveryResult:
        """Gửi email liên kết đặt lại mật khẩu một lần do Owner cấp."""
        reset_url = self._build_url(reset_path)
        body = (
            "Xin chào,\n\n"
            f"Owner ({issued_by_email}) đã cấp cho bạn liên kết đặt lại mật khẩu một lần "
            "cho tài khoản Crypidian Admin Web.\n\n"
            f"Liên kết đặt lại mật khẩu (hết hạn lúc {expires_at_text}):\n"
            f"{reset_url}\n\n"
            "Lưu ý: Nếu tài khoản đang bật 2FA, cần nhập thêm mã 6 chữ số từ Authenticator.\n"
            "Nếu bạn không yêu cầu đặt lại mật khẩu, hãy báo ngay cho Owner workspace.\n"
        )
        return await self._deliver(
            to_email=to_email,
            subject="[Crypidian] Liên kết đặt lại mật khẩu (dùng 1 lần)",
            body_text=body,
            success_detail=f"Đã gửi email đặt lại mật khẩu tới {to_email}.",
        )

    async def send_mfa_reset_notice_email(
        self,
        to_email: str,
        *,
        issued_by_email: str,
        reason: str,
    ) -> EmailDeliveryResult:
        """Gửi email cảnh báo bảo mật khi Owner đặt lại 2FA của thành viên."""
        body = (
            "Cảnh báo bảo mật Crypidian,\n\n"
            f"Owner ({issued_by_email}) vừa thực hiện đặt lại 2FA cho tài khoản của bạn.\n"
            f"Lý do ghi nhận: {reason}\n\n"
            "Toàn bộ phiên đăng nhập cũ đã bị thu hồi. Hãy nhận mã khôi phục 1 lần từ Owner, "
            "đăng nhập qua /admin/recovery-login và thiết lập lại Authenticator ngay.\n"
            "Nếu đây không phải yêu cầu của bạn, vui lòng liên hệ Owner ngay lập tức.\n"
        )
        return await self._deliver(
            to_email=to_email,
            subject="[Crypidian] Cảnh báo bảo mật: 2FA tài khoản vừa được đặt lại",
            body_text=body,
            success_detail=f"Đã gửi email cảnh báo đặt lại MFA tới {to_email}.",
        )
