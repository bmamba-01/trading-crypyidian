"""Giao diện HTML quản trị thành viên, lời mời, đặt lại MFA cho Owner (/admin/members)
và trang chấp nhận lời mời lần đầu (/admin/invite) (CRY-506 / WP-04G Task 5).
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, cast
from uuid import UUID

import pyotp
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from trading_bot.adapters.database.models import (
    AuditEvent,
    MfaFactor,
    RoleBinding,
    SecretReference,
    Session,
    UserAccount,
    UserInvitation,
    UserMembership,
)
from trading_bot.admin.approval_service import ApprovalError, ApprovalService, ApprovalTarget
from trading_bot.admin.members_router import (
    ACTION_MEMBER_INVITATION_CREATE,
    _current_now,
    _require_recent_mfa,
    build_permission_matrix,
    count_active_owners,
)
from trading_bot.admin.presentation import local_minute
from trading_bot.admin.qr_svg import render_qr_svg
from trading_bot.admin.web_router import (
    LOGIN_FORM_EXPIRED_MESSAGE,
    AdminHTMLRoute,
    _clear_login_csrf_cookie,
    _login_csrf_cookie_name,
    _parse_form,
    _set_login_csrf_cookie,
    _templates,
    _verify_form_csrf,
    issue_admin_csrf_token,
)
from trading_bot.application.outbox import UnitOfWork
from trading_bot.auth.account_security_router import get_account_security_service
from trading_bot.auth.email_delivery import AuthEmailService
from trading_bot.auth.mfa_recovery import AccountSecurityError
from trading_bot.auth.password_policy import PasswordPolicyViolation, validate_password_policy
from trading_bot.auth.password_reset import PasswordResetError, PasswordResetService
from trading_bot.auth.policy import Permission, Role
from trading_bot.auth.route_policy import CsrfMode, permission_route, public_route
from trading_bot.auth.router import (
    check_rate_limit,
    client_address,
    current_identity,
    get_rate_limiter,
    login_account_scope,
    record_rate_limit_failure,
    record_rate_limit_success,
)
from trading_bot.auth.security import PasswordManager, TotpManager
from trading_bot.auth.service import AuthIdentity

router = APIRouter(prefix="/admin", tags=["admin web"], route_class=AdminHTMLRoute)

_EPHEMERAL_INVITE_HMAC_KEY = secrets.token_bytes(32)
_ROLE_CHOICES: tuple[tuple[str, str], ...] = (
    (Role.OWNER.value, "Chủ sở hữu (Owner)"),
    (Role.RISK_ADMIN.value, "Quản trị rủi ro (Risk Admin)"),
    (Role.STRATEGY_ADMIN.value, "Quản trị chiến lược (Strategy Admin)"),
    (Role.OPERATOR.value, "Vận hành (Operator)"),
    (Role.ANALYST_REVIEWER.value, "Phân tích & Đánh giá (Analyst Reviewer)"),
)
_ROLE_LABEL_MAP = dict(_ROLE_CHOICES)


def _invite_hmac_key(request: Request) -> bytes:
    configured = getattr(request.app.state, "invite_hmac_key", None)
    if isinstance(configured, (bytes, bytearray)) and len(configured) >= 16:
        return bytes(configured)
    return _EPHEMERAL_INVITE_HMAC_KEY


def _sign_totp_secret(request: Request, secret: str) -> str:
    sig = hmac.new(_invite_hmac_key(request), secret.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{secret}.{sig}"


def _verify_signed_totp_secret(request: Request, token: str) -> str | None:
    if "." not in token:
        return None
    secret, sig = token.rsplit(".", 1)
    expected = hmac.new(
        _invite_hmac_key(request), secret.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    return secret


def _get_auth_email_service(request: Request) -> AuthEmailService | None:
    service = getattr(request.app.state, "auth_email_service", None)
    return cast(AuthEmailService, service) if isinstance(service, AuthEmailService) else None


async def _resolve_member_email(
    request: Request,
    *,
    workspace_id: UUID,
    membership_id: UUID,
) -> str | None:
    web_service = getattr(request.app.state, "member_admin_web_service", None)
    if web_service is not None:
        members, _ = await web_service.list_workspace_directory(workspace_id)
        for member in members:
            if str(member.get("membership_id", "")) == str(membership_id):
                email = str(member.get("email", "")).strip()
                return email or None
        return None

    sessions = getattr(request.app.state, "session_factory", None)
    if sessions is None:
        return None
    async with UnitOfWork(sessions, workspace_id=workspace_id) as unit:
        email = await unit.session.scalar(
            select(UserAccount.email_normalized)
            .join(UserMembership, UserMembership.user_id == UserAccount.id)
            .where(
                UserMembership.workspace_id == workspace_id,
                UserMembership.id == membership_id,
            )
        )
        return str(email).strip() if email else None


def _get_sessions(request: Request) -> async_sessionmaker[AsyncSession]:
    sessions = cast(
        async_sessionmaker[AsyncSession] | None,
        getattr(request.app.state, "session_factory", None),
    )
    if sessions is None:
        raise HTTPException(status_code=503, detail="Cơ sở dữ liệu thành viên chưa sẵn sàng.")
    return sessions


async def _load_members_and_invitations(
    request: Request, workspace_id: UUID
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    web_service = getattr(request.app.state, "member_admin_web_service", None)
    if web_service is not None:
        return await web_service.list_workspace_directory(workspace_id)

    sessions = _get_sessions(request)
    now = datetime.now(UTC)
    async with UnitOfWork(sessions, workspace_id=workspace_id) as unit:
        rows = (
            await unit.session.execute(
                select(UserMembership, UserAccount)
                .join(UserAccount, UserAccount.id == UserMembership.user_id)
                .where(UserMembership.workspace_id == workspace_id)
                .order_by(UserMembership.created_at.asc())
            )
        ).all()
        role_rows = (
            await unit.session.scalars(
                select(RoleBinding).where(RoleBinding.workspace_id == workspace_id)
            )
        ).all()
        roles_by_member: dict[UUID, list[str]] = {}
        for binding in role_rows:
            roles_by_member.setdefault(binding.membership_id, []).append(binding.role)

        mfa_rows = (
            await unit.session.scalars(
                select(MfaFactor).where(
                    MfaFactor.workspace_id == workspace_id,
                    MfaFactor.verified_at.is_not(None),
                )
            )
        ).all()
        mfa_member_ids = {factor.membership_id for factor in mfa_rows}

        sess_counts = dict(
            (
                await unit.session.execute(
                    select(Session.membership_id, func.count(Session.id))
                    .where(
                        Session.workspace_id == workspace_id,
                        Session.revoked_at.is_(None),
                        Session.expires_at > now,
                    )
                    .group_by(Session.membership_id)
                )
            ).all()
        )

        members = [
            {
                "membership_id": str(membership.id),
                "email": account.email_normalized,
                "status": membership.status,
                "roles": sorted(roles_by_member.get(membership.id, [])),
                "primary_role": (
                    sorted(roles_by_member.get(membership.id, []))[0]
                    if roles_by_member.get(membership.id)
                    else ""
                ),
                "mfa_enabled": membership.id in mfa_member_ids,
                "active_sessions": int(sess_counts.get(membership.id, 0)),
                "created_at_text": local_minute(membership.created_at),
            }
            for membership, account in rows
        ]

        inv_rows = (
            await unit.session.scalars(
                select(UserInvitation)
                .where(UserInvitation.workspace_id == workspace_id)
                .order_by(UserInvitation.created_at.desc())
            )
        ).all()
        invitations = [
            {
                "id": str(inv.id),
                "email": inv.email,
                "role": inv.role,
                "role_label": _ROLE_LABEL_MAP.get(inv.role, inv.role),
                "status": inv.status,
                "expires_at_text": local_minute(inv.expires_at),
            }
            for inv in inv_rows
        ]
    return members, invitations


async def _render_members_page(
    request: Request,
    identity: AuthIdentity,
    *,
    status_code: int = 200,
    notice: str | None = None,
    error: str | None = None,
    created_invite_url: str | None = None,
    created_reset_url: str | None = None,
    mfa_reset_result: dict[str, Any] | None = None,
) -> Response:
    csrf_token = await issue_admin_csrf_token(request)
    members, invitations = await _load_members_and_invitations(
        request, identity.principal.workspace_id
    )
    approval_required = getattr(request.app.state, "approval_service", None) is not None
    return _templates(request).TemplateResponse(
        request=request,
        name="admin/members.html",
        context={
            "identity": identity,
            "csrf_token": csrf_token,
            "members": members,
            "invitations": invitations,
            "role_choices": _ROLE_CHOICES,
            "role_labels": _ROLE_LABEL_MAP,
            "matrix": build_permission_matrix(),
            "approval_required": approval_required,
            "notice": notice,
            "error": error,
            "created_invite_url": created_invite_url,
            "created_reset_url": created_reset_url,
            "mfa_reset_result": mfa_reset_result,
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@router.get("/members", dependencies=[permission_route(Permission.MEMBER_WRITE)])
async def members_page(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    role_updated: int = 0,
    sessions_revoked: int = 0,
    invitation_revoked: int = 0,
    member_revoked: int = 0,
) -> Response:
    """Trang quản trị thành viên, lời mời và khôi phục MFA (chỉ Owner)."""
    notice: str | None = None
    if member_revoked:
        notice = "Đã thu hồi thành viên và toàn bộ phiên đăng nhập của họ."
    elif role_updated:
        notice = "Đã cập nhật vai trò thành viên và thu hồi các phiên cũ."
    elif sessions_revoked:
        notice = "Đã thu hồi toàn bộ phiên đăng nhập của thành viên."
    elif invitation_revoked:
        notice = "Đã thu hồi lời mời thành viên."
    return await _render_members_page(request, identity, notice=notice)


@router.post(
    "/members/{membership_id}/role",
    dependencies=[permission_route(Permission.MEMBER_WRITE, csrf=CsrfMode.FORM)],
)
async def update_member_role_form(
    membership_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Đổi vai trò thành viên; không cho hạ quyền owner cuối cùng."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    raw_role = values.get("role", "").strip()
    try:
        target_role = Role(raw_role)
    except ValueError:
        return await _render_members_page(
            request, identity, status_code=422, error="Vai trò không hợp lệ."
        )
    try:
        _require_recent_mfa(identity.principal)
    except HTTPException as exc:
        return await _render_members_page(
            request, identity, status_code=exc.status_code, error=str(exc.detail)
        )

    web_service = getattr(request.app.state, "member_admin_web_service", None)
    if web_service is not None:
        try:
            await web_service.update_member_role(
                identity.principal, membership_id=membership_id, role=target_role
            )
        except HTTPException as exc:
            return await _render_members_page(
                request, identity, status_code=exc.status_code, error=str(exc.detail)
            )
        return Response(
            status_code=303,
            headers={"Location": "/admin/members?role_updated=1", "Cache-Control": "no-store"},
        )

    sessions = _get_sessions(request)
    now = datetime.now(UTC)
    async with UnitOfWork(
        sessions,
        workspace_id=identity.principal.workspace_id,
        actor_membership_id=identity.principal.membership_id,
    ) as unit:
        target = await unit.session.scalar(
            select(UserMembership).where(
                UserMembership.workspace_id == identity.principal.workspace_id,
                UserMembership.id == membership_id,
            )
        )
        if target is None:
            return await _render_members_page(
                request, identity, status_code=404, error="Không tìm thấy thành viên."
            )
        existing = (
            await unit.session.scalars(
                select(RoleBinding).where(
                    RoleBinding.workspace_id == identity.principal.workspace_id,
                    RoleBinding.membership_id == membership_id,
                )
            )
        ).all()
        was_owner = any(b.role == Role.OWNER.value for b in existing)
        if was_owner and target_role is not Role.OWNER:
            owner_count = await unit.session.scalar(
                select(func.count(RoleBinding.id))
                .join(
                    UserMembership,
                    (UserMembership.workspace_id == RoleBinding.workspace_id)
                    & (UserMembership.id == RoleBinding.membership_id),
                )
                .where(
                    RoleBinding.workspace_id == identity.principal.workspace_id,
                    RoleBinding.role == Role.OWNER.value,
                    UserMembership.status == "ACTIVE",
                )
            )
            if int(owner_count or 0) <= 1:
                return await _render_members_page(
                    request,
                    identity,
                    status_code=409,
                    error="Không thể hạ quyền owner cuối cùng của workspace.",
                )
        for binding in existing:
            await unit.session.delete(binding)
        unit.session.add(
            RoleBinding(
                workspace_id=identity.principal.workspace_id,
                membership_id=membership_id,
                role=target_role.value,
            )
        )
        active_sessions = (
            await unit.session.scalars(
                select(Session).where(
                    Session.workspace_id == identity.principal.workspace_id,
                    Session.membership_id == membership_id,
                    Session.revoked_at.is_(None),
                )
            )
        ).all()
        for sess in active_sessions:
            sess.revoked_at = now
        unit.session.add(
            AuditEvent(
                workspace_id=identity.principal.workspace_id,
                actor_membership_id=identity.principal.membership_id,
                action="member.role_updated",
                target_type="user_membership",
                target_id=membership_id,
                reason=f"Đổi vai trò sang {target_role.value}",
                request_id=unit.request_id,
                occurred_at=now,
            )
        )
    return Response(
        status_code=303,
        headers={"Location": "/admin/members?role_updated=1", "Cache-Control": "no-store"},
    )


@router.post(
    "/members/{membership_id}/revoke",
    dependencies=[permission_route(Permission.MEMBER_WRITE, csrf=CsrfMode.FORM)],
)
async def revoke_member_form(
    membership_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Thu hồi thành viên khỏi workspace (REVOKED + thu hồi phiên ngay)."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    reason = values.get("reason", "").strip()
    if len(reason) < 3:
        return await _render_members_page(
            request, identity, status_code=422, error="Vui lòng nhập lý do thu hồi hợp lệ."
        )
    try:
        _require_recent_mfa(identity.principal)
    except HTTPException as exc:
        return await _render_members_page(
            request, identity, status_code=exc.status_code, error=str(exc.detail)
        )
    if membership_id == identity.principal.membership_id:
        return await _render_members_page(
            request, identity, status_code=409, error="Không thể tự thu hồi chính mình."
        )
    sessions = _get_sessions(request)
    now = datetime.now(UTC)
    async with UnitOfWork(
        sessions,
        workspace_id=identity.principal.workspace_id,
        actor_membership_id=identity.principal.membership_id,
    ) as unit:
        target = await unit.session.scalar(
            select(UserMembership).where(
                UserMembership.workspace_id == identity.principal.workspace_id,
                UserMembership.id == membership_id,
            )
        )
        if target is None or target.status == "REVOKED":
            return await _render_members_page(
                request,
                identity,
                status_code=404 if target is None else 409,
                error="Không tìm thấy thành viên hoặc đã bị thu hồi.",
            )
        target_roles = (
            await unit.session.scalars(
                select(RoleBinding).where(
                    RoleBinding.workspace_id == identity.principal.workspace_id,
                    RoleBinding.membership_id == membership_id,
                )
            )
        ).all()
        if (
            target.status == "ACTIVE"
            and any(r.role == Role.OWNER.value for r in target_roles)
            and await count_active_owners(unit, identity.principal.workspace_id) <= 1
        ):
            return await _render_members_page(
                request,
                identity,
                status_code=409,
                error="Không thể thu hồi owner ACTIVE cuối cùng.",
            )
        old_status = target.status
        target.status = "REVOKED"
        active_sessions = (
            await unit.session.scalars(
                select(Session).where(
                    Session.workspace_id == identity.principal.workspace_id,
                    Session.membership_id == membership_id,
                    Session.revoked_at.is_(None),
                )
            )
        ).all()
        for sess in active_sessions:
            sess.revoked_at = now
        unit.session.add(
            AuditEvent(
                workspace_id=identity.principal.workspace_id,
                actor_membership_id=identity.principal.membership_id,
                action="member.revoked",
                target_type="user_membership",
                target_id=membership_id,
                reason=reason,
                before_hash=old_status,
                after_hash="REVOKED",
                request_id=unit.request_id,
                occurred_at=now,
            )
        )
    return Response(
        status_code=303,
        headers={"Location": "/admin/members?member_revoked=1", "Cache-Control": "no-store"},
    )


@router.post(
    "/members/{membership_id}/sessions/revoke-all",
    dependencies=[permission_route(Permission.MEMBER_WRITE, csrf=CsrfMode.FORM)],
)
async def revoke_member_sessions_form(
    membership_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Thu hồi toàn bộ phiên đăng nhập của một thành viên (chỉ Owner)."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    web_service = getattr(request.app.state, "member_admin_web_service", None)
    if web_service is not None:
        await web_service.revoke_all_sessions(identity.principal, membership_id=membership_id)
        return Response(
            status_code=303,
            headers={"Location": "/admin/members?sessions_revoked=1", "Cache-Control": "no-store"},
        )

    sessions = _get_sessions(request)
    now = datetime.now(UTC)
    async with UnitOfWork(
        sessions,
        workspace_id=identity.principal.workspace_id,
        actor_membership_id=identity.principal.membership_id,
    ) as unit:
        active_sessions = (
            await unit.session.scalars(
                select(Session).where(
                    Session.workspace_id == identity.principal.workspace_id,
                    Session.membership_id == membership_id,
                    Session.revoked_at.is_(None),
                )
            )
        ).all()
        for sess in active_sessions:
            sess.revoked_at = now
        unit.session.add(
            AuditEvent(
                workspace_id=identity.principal.workspace_id,
                actor_membership_id=identity.principal.membership_id,
                action="member.sessions_revoked_all",
                target_type="user_membership",
                target_id=membership_id,
                reason="Owner thu hồi toàn bộ phiên thành viên",
                request_id=unit.request_id,
                occurred_at=now,
            )
        )
    return Response(
        status_code=303,
        headers={"Location": "/admin/members?sessions_revoked=1", "Cache-Control": "no-store"},
    )


@router.post(
    "/members/{membership_id}/mfa-reset",
    dependencies=[permission_route(Permission.MEMBER_WRITE, csrf=CsrfMode.FORM)],
)
async def admin_reset_member_mfa_form(
    membership_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Đặt lại MFA thành viên và cấp mã khôi phục 1 lần mà không lộ TOTP secret."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    current_password = values.get("current_password", "")
    reason = values.get("reason", "").strip()
    identity_verified = values.get("identity_verified", "") in {"1", "true", "on"}
    if not current_password or len(reason) < 5:
        return await _render_members_page(
            request,
            identity,
            status_code=422,
            error="Cần nhập mật khẩu Owner và lý do đặt lại MFA tối thiểu 5 ký tự.",
        )
    security_service = get_account_security_service(request)
    try:
        result = await security_service.admin_reset_member_mfa(
            identity.principal,
            target_membership_id=membership_id,
            current_password=current_password,
            reason=reason,
            identity_verified=identity_verified,
            issue_one_time_recovery_code=True,
        )
    except AccountSecurityError as error:
        return await _render_members_page(
            request, identity, status_code=error.status_code, error=error.message
        )
    notice = "Đã đặt lại MFA cho thành viên; hãy gửi mã khôi phục một lần bên dưới."
    email_service = _get_auth_email_service(request)
    if email_service is not None and email_service.is_configured:
        target_email = await _resolve_member_email(
            request,
            workspace_id=identity.principal.workspace_id,
            membership_id=membership_id,
        )
        if target_email:
            email_res = await email_service.send_mfa_reset_notice_email(
                target_email,
                issued_by_email=identity.email,
                reason=reason,
            )
            notice = f"{notice} {email_res.detail}"
    return await _render_members_page(
        request,
        identity,
        notice=notice,
        mfa_reset_result=result,
    )


@router.post(
    "/members/invitations",
    dependencies=[permission_route(Permission.MEMBER_WRITE, csrf=CsrfMode.FORM)],
)
async def create_member_invitation_form(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Tạo lời mời thành viên mới (token 1 lần) từ màn hình Owner."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    email = values.get("email", "").strip().lower()
    raw_role = values.get("role", "").strip()
    reason = values.get("reason", "").strip()
    raw_hours = values.get("expires_hours", "24").strip()
    raw_approval_id = values.get("approval_id", "").strip()
    try:
        role = Role(raw_role)
        expires_hours = max(1, min(168, int(raw_hours)))
    except ValueError:
        return await _render_members_page(
            request, identity, status_code=422, error="Vai trò hoặc thời hạn lời mời không hợp lệ."
        )
    if "@" not in email or len(reason) < 3:
        return await _render_members_page(
            request, identity, status_code=422, error="Vui lòng nhập email và lý do hợp lệ."
        )

    web_service = getattr(request.app.state, "member_admin_web_service", None)
    if web_service is not None:
        raw_token = await web_service.create_invitation(
            identity.principal,
            email=email,
            role=role,
            expires_hours=expires_hours,
            reason=reason,
        )
        invite_url = f"/admin/invite?workspace={identity.principal.workspace_id}&token={raw_token}"
        notice = f"Đã tạo lời mời cho {email}. Link mời chỉ hiển thị một lần."
        email_service = _get_auth_email_service(request)
        if email_service is not None:
            email_res = await email_service.send_invitation_email(
                email,
                invite_path=invite_url,
                role_label=_ROLE_LABEL_MAP.get(role.value, role.value),
                expires_hours=expires_hours,
                invited_by_email=identity.email,
            )
            notice = f"{notice} {email_res.detail}"
        return await _render_members_page(
            request,
            identity,
            notice=notice,
            created_invite_url=invite_url,
        )

    approval_service = cast(
        ApprovalService | None, getattr(request.app.state, "approval_service", None)
    )
    approval_uuid: UUID | None = None
    if approval_service is not None:
        if not raw_approval_id:
            return await _render_members_page(
                request,
                identity,
                status_code=409,
                error="Tạo lời mời thành viên cần mã phê duyệt độc lập (approval_id).",
            )
        try:
            approval_uuid = UUID(raw_approval_id)
        except ValueError:
            return await _render_members_page(
                request, identity, status_code=422, error="approval_id không hợp lệ."
            )

    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    now = datetime.now(UTC)
    sessions = _get_sessions(request)
    async with UnitOfWork(sessions, workspace_id=identity.principal.workspace_id) as unit:
        if approval_service is not None and approval_uuid is not None:
            try:
                await approval_service.consume_request(
                    unit.session,
                    identity.principal,
                    approval_uuid,
                    expected_action=ACTION_MEMBER_INVITATION_CREATE,
                    expected_target=ApprovalTarget(
                        action=ACTION_MEMBER_INVITATION_CREATE,
                        subject_type="workspace",
                        subject_id=identity.principal.workspace_id,
                        payload={"email": email, "role": role.value},
                    ),
                    expected_revision=None,
                )
            except ApprovalError as exc:
                return await _render_members_page(
                    request, identity, status_code=exc.status_code, error=exc.message
                )
        invitation = UserInvitation(
            workspace_id=identity.principal.workspace_id,
            email=email,
            role=role.value,
            token_hash=token_hash,
            invited_by=identity.principal.membership_id,
            status="PENDING",
            expires_at=now + timedelta(hours=expires_hours),
        )
        unit.session.add(invitation)
        await unit.session.flush()
        unit.session.add(
            AuditEvent(
                workspace_id=identity.principal.workspace_id,
                actor_membership_id=identity.principal.membership_id,
                action="member.invitation_created",
                target_type="user_invitation",
                target_id=invitation.id,
                reason=reason,
                after_hash=token_hash[:16],
                request_id=unit.request_id,
                occurred_at=now,
            )
        )
    invite_url = f"/admin/invite?workspace={identity.principal.workspace_id}&token={raw_token}"
    notice = f"Đã tạo lời mời cho {email}. Link mời chỉ hiển thị một lần."
    email_service = _get_auth_email_service(request)
    if email_service is not None:
        email_res = await email_service.send_invitation_email(
            email,
            invite_path=invite_url,
            role_label=_ROLE_LABEL_MAP.get(role.value, role.value),
            expires_hours=expires_hours,
            invited_by_email=identity.email,
        )
        notice = f"{notice} {email_res.detail}"
    return await _render_members_page(
        request,
        identity,
        notice=notice,
        created_invite_url=invite_url,
    )


@router.post(
    "/members/invitations/{invitation_id}/revoke",
    dependencies=[permission_route(Permission.MEMBER_WRITE, csrf=CsrfMode.FORM)],
)
async def revoke_member_invitation_form(
    invitation_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Thu hồi lời mời đang ở trạng thái PENDING."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    web_service = getattr(request.app.state, "member_admin_web_service", None)
    if web_service is not None:
        await web_service.revoke_invitation(identity.principal, invitation_id=invitation_id)
        return Response(
            status_code=303,
            headers={
                "Location": "/admin/members?invitation_revoked=1",
                "Cache-Control": "no-store",
            },
        )
    sessions = _get_sessions(request)
    async with UnitOfWork(sessions, workspace_id=identity.principal.workspace_id) as unit:
        invitation = await unit.session.scalar(
            select(UserInvitation).where(
                UserInvitation.workspace_id == identity.principal.workspace_id,
                UserInvitation.id == invitation_id,
            )
        )
        if invitation is None:
            return await _render_members_page(
                request, identity, status_code=404, error="Không tìm thấy lời mời."
            )
        if invitation.status != "PENDING":
            return await _render_members_page(
                request, identity, status_code=409, error="Chỉ thu hồi được lời mời PENDING."
            )
        invitation.status = "REVOKED"
    return Response(
        status_code=303,
        headers={"Location": "/admin/members?invitation_revoked=1", "Cache-Control": "no-store"},
    )


def _render_invite_page(
    request: Request,
    *,
    workspace: str,
    token: str,
    totp_secret: str | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    csrf_token = secrets.token_urlsafe(32)
    secret = totp_secret or TotpManager().generate_secret()
    setup_uri = TotpManager().provisioning_uri(secret, account="invited-member")
    page = _templates(request).TemplateResponse(
        request=request,
        name="admin/invite_accept.html",
        context={
            "identity": None,
            "csrf_token": csrf_token,
            "workspace": workspace,
            "invite_token": token,
            "totp_secret": secret,
            "signed_totp_secret": _sign_totp_secret(request, secret),
            "totp_qr_svg": render_qr_svg(setup_uri),
            "error": error,
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )
    _set_login_csrf_cookie(page, request, csrf_token)
    return page


@router.get(
    "/invite",
    dependencies=[
        public_route(reason="Trang chấp nhận lời mời thành viên lần đầu và cài đặt 2FA.")
    ],
)
async def accept_invite_page(
    request: Request,
    workspace: str = "",
    token: str = "",
) -> Response:
    """Hiển thị form đặt mật khẩu & quét QR 2FA cho thành viên được mời."""
    return _render_invite_page(request, workspace=workspace, token=token)


@router.post(
    "/invite",
    dependencies=[
        public_route(
            reason="Xác nhận lời mời thành viên: đặt mật khẩu >= 14 ký tự và kích hoạt TOTP 2FA.",
            csrf=CsrfMode.LOGIN_COOKIE,
        )
    ],
)
async def submit_accept_invite(request: Request) -> Response:
    """Kích hoạt tài khoản thành viên được mời sau khi kiểm tra mật khẩu & mã TOTP."""
    values = await _parse_form(request)
    cookie_token = request.cookies.get(_login_csrf_cookie_name(request), "")
    form_token = values.get("csrf_token", "")
    workspace = values.get("workspace", "").strip()
    invite_token = values.get("invite_token", "").strip()
    password = values.get("password", "")
    confirm_password = values.get("confirm_password", "")
    totp_code = values.get("totp_code", "").strip()
    signed_secret = values.get("signed_totp_secret", "").strip()

    if not cookie_token or not form_token or not hmac.compare_digest(cookie_token, form_token):
        return _render_invite_page(
            request,
            workspace=workspace,
            token=invite_token,
            error=LOGIN_FORM_EXPIRED_MESSAGE,
            status_code=403,
        )

    totp_secret = _verify_signed_totp_secret(request, signed_secret)
    if totp_secret is None:
        return _render_invite_page(
            request,
            workspace=workspace,
            token=invite_token,
            error="Phiên thiết lập 2FA không hợp lệ, vui lòng tải lại trang.",
            status_code=400,
        )
    policy_error: str | None = None
    if password != confirm_password:
        policy_error = "Mật khẩu cần khớp với phần xác nhận."
    else:
        try:
            validate_password_policy(password)
        except PasswordPolicyViolation as violation:
            policy_error = violation.message
    if policy_error is not None:
        return _render_invite_page(
            request,
            workspace=workspace,
            token=invite_token,
            totp_secret=totp_secret,
            error=policy_error,
            status_code=422,
        )
    if not pyotp.TOTP(totp_secret).verify(totp_code):
        return _render_invite_page(
            request,
            workspace=workspace,
            token=invite_token,
            totp_secret=totp_secret,
            error="Mã xác thực 6 chữ số không khớp với mã QR.",
            status_code=422,
        )

    try:
        workspace_id = UUID(workspace)
    except ValueError:
        return _render_invite_page(
            request,
            workspace=workspace,
            token=invite_token,
            totp_secret=totp_secret,
            error="Mã workspace trong lời mời không hợp lệ.",
            status_code=422,
        )

    web_service = getattr(request.app.state, "member_admin_web_service", None)
    if web_service is not None:
        try:
            await web_service.accept_invitation(
                workspace_id=workspace_id,
                invite_token=invite_token,
                password=password,
                totp_secret=totp_secret,
            )
        except HTTPException as exc:
            return _render_invite_page(
                request,
                workspace=workspace,
                token=invite_token,
                totp_secret=totp_secret,
                error=str(exc.detail),
                status_code=exc.status_code,
            )
    else:
        sessions = _get_sessions(request)
        secret_provider = getattr(request.app.state, "mfa_secret_provider", None)
        if secret_provider is None:
            raise HTTPException(status_code=503, detail="Dịch vụ MFA chưa sẵn sàng.")
        token_hash = hashlib.sha256(invite_token.encode("utf-8")).hexdigest()
        now = _current_now(request)
        password_hash = PasswordManager().hash(password)
        async with UnitOfWork(sessions, workspace_id=workspace_id) as unit:
            invitation = await unit.session.scalar(
                select(UserInvitation).where(
                    UserInvitation.workspace_id == workspace_id,
                    UserInvitation.token_hash == token_hash,
                )
            )
            if invitation is None or invitation.status != "PENDING" or invitation.expires_at <= now:
                return _render_invite_page(
                    request,
                    workspace=workspace,
                    token=invite_token,
                    totp_secret=totp_secret,
                    error="Lời mời không tồn tại, đã sử dụng hoặc đã hết hạn.",
                    status_code=404,
                )
            account = await unit.session.scalar(
                select(UserAccount).where(UserAccount.email_normalized == invitation.email)
            )
            if account is None:
                account = UserAccount(
                    email_normalized=invitation.email,
                    password_hash=password_hash,
                    status="ACTIVE",
                )
                unit.session.add(account)
                await unit.session.flush()
            else:
                account.password_hash = password_hash
                account.status = "ACTIVE"

            membership = UserMembership(
                workspace_id=workspace_id,
                user_id=account.id,
                status="ACTIVE",
            )
            unit.session.add(membership)
            await unit.session.flush()
            unit.session.add(
                RoleBinding(
                    workspace_id=workspace_id,
                    membership_id=membership.id,
                    role=invitation.role,
                )
            )
            ref = secret_provider.store_mfa_secret(workspace_id, totp_secret)
            unit.session.add(
                SecretReference(
                    workspace_id=workspace_id,
                    provider="local_mfa",
                    reference_key=ref,
                    status="ACTIVE",
                )
            )
            unit.session.add(
                MfaFactor(
                    workspace_id=workspace_id,
                    membership_id=membership.id,
                    factor_type="TOTP",
                    secret_reference=ref,
                    verified_at=now,
                )
            )
            invitation.status = "ACCEPTED"
            invitation.accepted_at = now
            unit.session.add(
                AuditEvent(
                    workspace_id=workspace_id,
                    actor_membership_id=membership.id,
                    action="member.invitation_accepted",
                    target_type="user_invitation",
                    target_id=invitation.id,
                    reason="Thành viên chấp nhận lời mời và kích hoạt 2FA",
                    request_id=unit.request_id,
                    occurred_at=now,
                )
            )

    response = Response(
        status_code=303,
        headers={
            "Location": "/admin/login?invited=1",
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
        },
    )
    _clear_login_csrf_cookie(response, request)
    return response


def _get_password_reset_service(request: Request) -> PasswordResetService:
    service = cast(
        PasswordResetService | None,
        getattr(request.app.state, "password_reset_service", None),
    )
    if service is None:
        raise HTTPException(status_code=503, detail="Dịch vụ đặt lại mật khẩu chưa sẵn sàng.")
    return service


@router.post(
    "/members/{membership_id}/password-reset-token",
    dependencies=[permission_route(Permission.MEMBER_WRITE, csrf=CsrfMode.FORM)],
)
async def issue_member_password_reset_token_form(
    membership_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Owner cấp mã đặt lại mật khẩu một lần cho thành viên (không đặt mật khẩu thay user)."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    current_password = values.get("current_password", "")
    reason = values.get("reason", "").strip()
    if not current_password or len(reason) < 5:
        return await _render_members_page(
            request,
            identity,
            status_code=422,
            error="Cần nhập mật khẩu Owner và lý do cấp mã tối thiểu 5 ký tự.",
        )
    reset_service = _get_password_reset_service(request)
    try:
        result = await reset_service.issue_reset_token(
            identity.principal,
            target_membership_id=membership_id,
            current_password=current_password,
            reason=reason,
        )
    except PasswordResetError as error:
        return await _render_members_page(
            request, identity, status_code=error.status_code, error=error.message
        )
    reset_path = str(result.get("reset_path") or "")
    notice = "Đã tạo mã đặt lại mật khẩu một lần; hãy gửi link dưới đây cho thành viên."
    email_service = _get_auth_email_service(request)
    if email_service is not None and reset_path:
        target_email = str(result.get("target_email") or "").strip() or (
            await _resolve_member_email(
                request,
                workspace_id=identity.principal.workspace_id,
                membership_id=membership_id,
            )
            or ""
        )
        if target_email:
            email_res = await email_service.send_password_reset_email(
                target_email,
                reset_path=reset_path,
                expires_at_text=str(result.get("expires_at") or "trong vòng 20 phút"),
                issued_by_email=identity.email,
            )
            notice = f"{notice} {email_res.detail}"
    return await _render_members_page(
        request,
        identity,
        notice=notice,
        created_reset_url=reset_path,
    )


def _render_reset_password_page(
    request: Request,
    *,
    workspace: str = "",
    reset_token: str = "",
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    csrf_token = secrets.token_urlsafe(32)
    page = _templates(request).TemplateResponse(
        request=request,
        name="admin/reset_password.html",
        context={
            "identity": None,
            "csrf_token": csrf_token,
            "workspace": workspace,
            "reset_token": reset_token,
            "error": error,
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )
    _set_login_csrf_cookie(page, request, csrf_token)
    return page


@router.get(
    "/reset-password",
    dependencies=[public_route(reason="Trang đặt lại mật khẩu bằng token một lần do Owner cấp.")],
)
async def reset_password_page(
    request: Request,
    workspace: str = "",
    token: str = "",
) -> Response:
    """Hiển thị form đặt lại mật khẩu qua token một lần."""
    return _render_reset_password_page(request, workspace=workspace, reset_token=token)


@router.post(
    "/reset-password",
    dependencies=[
        public_route(
            reason="Xử lý đặt lại mật khẩu bằng token một lần có TTL, TOTP và rate limit.",
            csrf=CsrfMode.LOGIN_COOKIE,
        )
    ],
)
async def submit_reset_password(request: Request) -> Response:
    """Xác nhận token đặt lại mật khẩu một lần, đặt mật khẩu >= 14 ký tự và thu hồi phiên cũ."""
    values = await _parse_form(request)
    cookie_token = request.cookies.get(_login_csrf_cookie_name(request), "")
    form_token = values.get("csrf_token", "")
    workspace = values.get("workspace", "").strip()
    reset_token = values.get("reset_token", "").strip()
    totp_code = values.get("totp_code", "").strip() or None
    new_password = values.get("new_password", "")
    confirm_password = values.get("confirm_password", "")

    if not cookie_token or not form_token or not hmac.compare_digest(cookie_token, form_token):
        return _render_reset_password_page(
            request,
            workspace=workspace,
            reset_token=reset_token,
            error=LOGIN_FORM_EXPIRED_MESSAGE,
            status_code=403,
        )
    if len(new_password) < 14 or new_password != confirm_password:
        return _render_reset_password_page(
            request,
            workspace=workspace,
            reset_token=reset_token,
            error="Mật khẩu mới cần tối thiểu 14 ký tự và khớp với phần xác nhận.",
            status_code=422,
        )
    try:
        workspace_id = UUID(workspace)
    except ValueError:
        return _render_reset_password_page(
            request,
            workspace=workspace,
            reset_token=reset_token,
            error="Workspace ID không hợp lệ.",
            status_code=422,
        )

    limiter = get_rate_limiter(request)
    address = client_address(request)
    scope = login_account_scope(workspace)
    decision = await check_rate_limit(limiter, address, workspace, account_scope=scope)
    if not decision.allowed:
        return _render_reset_password_page(
            request,
            workspace=workspace,
            reset_token=reset_token,
            error="Thử lại sau khi hết thời gian giới hạn.",
            status_code=429,
        )

    reset_service = _get_password_reset_service(request)
    try:
        await reset_service.consume_reset_token(
            workspace_id=workspace_id,
            reset_token=reset_token,
            new_password=new_password,
            totp_code=totp_code,
        )
    except PasswordResetError as error:
        await record_rate_limit_failure(limiter, address, workspace, account_scope=scope)
        return _render_reset_password_page(
            request,
            workspace=workspace,
            reset_token=reset_token,
            error=error.message,
            status_code=error.status_code,
        )

    await record_rate_limit_success(limiter, address, workspace, account_scope=scope)
    response = Response(
        status_code=303,
        headers={
            "Location": "/admin/login?password_reset=1",
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
        },
    )
    _clear_login_csrf_cookie(response, request)
    return response
