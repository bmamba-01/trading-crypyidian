"""Dịch vụ cấp và tiêu thụ token đặt lại mật khẩu một lần có kiểm soát (CRY-507)."""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from trading_bot.adapters.database.models import (
    AuditEvent,
    MfaFactor,
    PasswordResetToken,
    Session,
    UserAccount,
    UserMembership,
)
from trading_bot.application.outbox import UnitOfWork
from trading_bot.auth.mfa_recovery import (
    TOTP_DRIFT_WINDOW_STEPS,
    _require_recent_mfa,
)
from trading_bot.auth.password_policy import (
    PasswordPolicyViolation,
    validate_password_policy,
)
from trading_bot.auth.policy import Permission, Principal, authorize
from trading_bot.auth.security import PasswordManager, TotpManager

DEFAULT_RESET_TOKEN_TTL_MINUTES = 20
MAX_RESET_TOKEN_TTL_MINUTES = 60


class PasswordResetError(Exception):
    """Lỗi nghiệp vụ khi cấp hoặc sử dụng token đặt lại mật khẩu."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _hash_reset_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


class PasswordResetService:
    """Cấp token reset 1 lần (chỉ Owner) và xác nhận đặt lại mật khẩu cho mọi role."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        secret_provider: Any | None = None,
        password_manager: PasswordManager | None = None,
        totp: TotpManager | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._sessions = sessions
        self._secret_provider = secret_provider
        self._passwords = password_manager or PasswordManager()
        self._totp = totp or TotpManager()
        self._clock = clock or (lambda: datetime.now(UTC))

    async def issue_reset_token(
        self,
        principal: Principal,
        *,
        target_membership_id: UUID,
        current_password: str,
        reason: str,
        ttl_minutes: int = DEFAULT_RESET_TOKEN_TTL_MINUTES,
    ) -> dict[str, Any]:
        """Owner cấp token reset một lần (TTL ngắn); Owner không tự đặt mật khẩu thay user."""
        if not authorize(principal, Permission.MEMBER_WRITE):
            raise PasswordResetError(403, "FORBIDDEN", "Chỉ Owner mới có quyền cấp mã đặt lại.")
        now = self._clock()
        try:
            _require_recent_mfa(principal, now)
        except Exception as exc:
            raise PasswordResetError(
                403, "RECENT_MFA_REQUIRED", "Cần xác thực MFA gần đây để cấp mã đặt lại."
            ) from exc

        clean_reason = reason.strip()
        if len(clean_reason) < 5:
            raise PasswordResetError(422, "INVALID_REASON", "Lý do cấp mã cần tối thiểu 5 ký tự.")
        bounded_ttl = max(5, min(MAX_RESET_TOKEN_TTL_MINUTES, ttl_minutes))
        raw_token = secrets.token_urlsafe(32)
        token_hash = _hash_reset_token(raw_token)
        expires_at = now + timedelta(minutes=bounded_ttl)

        async with UnitOfWork(
            self._sessions,
            workspace_id=principal.workspace_id,
            actor_membership_id=principal.membership_id,
        ) as unit:
            actor_account = await unit.session.scalar(
                select(UserAccount).where(
                    UserAccount.id == principal.user_id,
                    UserAccount.status == "ACTIVE",
                )
            )
            if actor_account is None or not self._passwords.verify(
                actor_account.password_hash, current_password
            ):
                raise PasswordResetError(
                    401, "INVALID_PASSWORD", "Mật khẩu Owner hiện tại không đúng."
                )

            target_member = await unit.session.scalar(
                select(UserMembership).where(
                    UserMembership.workspace_id == principal.workspace_id,
                    UserMembership.id == target_membership_id,
                    UserMembership.status == "ACTIVE",
                )
            )
            if target_member is None:
                raise PasswordResetError(
                    404, "MEMBER_NOT_FOUND", "Không tìm thấy thành viên đang hoạt động."
                )

            target_user_email = await unit.session.scalar(
                select(UserAccount.email_normalized).where(UserAccount.id == target_member.user_id)
            )
            row = PasswordResetToken(
                workspace_id=principal.workspace_id,
                membership_id=target_membership_id,
                issued_by_membership_id=principal.membership_id,
                token_hash=token_hash,
                reason=clean_reason,
                expires_at=expires_at,
            )
            unit.session.add(row)
            await unit.session.flush()
            unit.session.add(
                AuditEvent(
                    workspace_id=principal.workspace_id,
                    actor_membership_id=principal.membership_id,
                    action="member.password_reset_issued",
                    target_type="user_membership",
                    target_id=target_membership_id,
                    reason=clean_reason,
                    after_hash=token_hash[:16],
                    occurred_at=now,
                )
            )

        reset_path = f"/admin/reset-password?workspace={principal.workspace_id}&token={raw_token}"
        return {
            "reset_token": raw_token,
            "expires_at": expires_at.isoformat(),
            "reset_path": reset_path,
            "target_email": str(target_user_email or ""),
        }

    async def consume_reset_token(
        self,
        *,
        workspace_id: UUID,
        reset_token: str,
        new_password: str,
        totp_code: str | None = None,
    ) -> dict[str, Any]:
        """Thành viên tự đặt mật khẩu mới >= 14 ký tự bằng token một lần; thu hồi mọi phiên."""
        try:
            validate_password_policy(new_password)
        except PasswordPolicyViolation as error:
            raise PasswordResetError(422, error.code, error.message) from error

        now = self._clock()
        token_hash = _hash_reset_token(reset_token.strip())
        new_hash = self._passwords.hash(new_password)

        async with UnitOfWork(self._sessions, workspace_id=workspace_id) as unit:
            token_row = await unit.session.scalar(
                select(PasswordResetToken)
                .where(
                    PasswordResetToken.workspace_id == workspace_id,
                    PasswordResetToken.token_hash == token_hash,
                )
                .with_for_update()
            )
            if token_row is None or token_row.used_at is not None or token_row.expires_at <= now:
                raise PasswordResetError(
                    401,
                    "INVALID_RESET_TOKEN",
                    "Mã đặt lại mật khẩu không hợp lệ, đã sử dụng hoặc đã hết hạn.",
                )

            membership = await unit.session.scalar(
                select(UserMembership).where(
                    UserMembership.workspace_id == workspace_id,
                    UserMembership.id == token_row.membership_id,
                    UserMembership.status == "ACTIVE",
                )
            )
            if membership is None:
                raise PasswordResetError(
                    403, "INACTIVE_MEMBER", "Tài khoản thành viên không còn hoạt động."
                )

            account = await unit.session.scalar(
                select(UserAccount).where(
                    UserAccount.id == membership.user_id,
                    UserAccount.status == "ACTIVE",
                )
            )
            if account is None:
                raise PasswordResetError(403, "INACTIVE_ACCOUNT", "Tài khoản không còn hoạt động.")

            active_factor = await unit.session.scalar(
                select(MfaFactor)
                .where(
                    MfaFactor.workspace_id == workspace_id,
                    MfaFactor.membership_id == membership.id,
                    MfaFactor.factor_type == "TOTP",
                    MfaFactor.verified_at.is_not(None),
                )
                .with_for_update()
            )
            if active_factor is not None and self._secret_provider is not None:
                clean_code = (totp_code or "").strip()
                secret = self._secret_provider.resolve_mfa_secret(
                    workspace_id, active_factor.secret_reference
                )
                counter = self._totp.matching_counter(
                    secret, clean_code, now, valid_window=TOTP_DRIFT_WINDOW_STEPS
                )
                if counter is None or (
                    active_factor.last_used_counter is not None
                    and counter <= active_factor.last_used_counter
                ):
                    raise PasswordResetError(
                        401, "INVALID_TOTP_CODE", "Mã xác thực TOTP 6 chữ số không hợp lệ."
                    )
                active_factor.last_used_counter = counter

            account.password_hash = new_hash
            account.updated_at = now
            token_row.used_at = now

            active_sessions = (
                await unit.session.scalars(
                    select(Session).where(
                        Session.workspace_id == workspace_id,
                        Session.membership_id == membership.id,
                        Session.revoked_at.is_(None),
                    )
                )
            ).all()
            for sess in active_sessions:
                sess.revoked_at = now

            unit.session.add(
                AuditEvent(
                    workspace_id=workspace_id,
                    actor_membership_id=membership.id,
                    action="member.password_reset_completed",
                    target_type="user_membership",
                    target_id=membership.id,
                    reason="Thành viên đặt lại mật khẩu bằng token một lần",
                    occurred_at=now,
                )
            )

        return {"reset": True, "revoked_sessions": len(active_sessions)}
