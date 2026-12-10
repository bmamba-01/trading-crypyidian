"""Giao diện HTML cấu hình gốc WorkspaceSettings (/admin/settings)
và quản lý tham chiếu khóa bí mật (/admin/secrets) cho WP-04B (CRY-273).
"""

from __future__ import annotations

import hashlib
from typing import Annotated, Any, cast
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from trading_bot.adapters.database.models import AuditEvent, SecretReference
from trading_bot.admin.members_router import _require_recent_mfa
from trading_bot.admin.presentation import local_minute
from trading_bot.admin.settings_service import SettingsAdminError, SettingsAdminService
from trading_bot.admin.web_router import (
    AdminHTMLRoute,
    _parse_form,
    _templates,
    _verify_form_csrf,
    issue_admin_csrf_token,
)
from trading_bot.application.outbox import UnitOfWork
from trading_bot.auth.policy import Permission, Role, authorize
from trading_bot.auth.route_policy import CsrfMode, permission_route
from trading_bot.auth.router import current_identity
from trading_bot.auth.service import AuthIdentity
from trading_bot.observability.security_audit import (
    SecretRotationService,
    request_security_audit_scope,
)

router = APIRouter(prefix="/admin", tags=["admin governance"], route_class=AdminHTMLRoute)

_SECRET_PROVIDERS: tuple[tuple[str, str], ...] = (
    ("ENV_FILE", "Tệp bí mật nội bộ (ENV_FILE)"),
    ("VAULT", "Kho khóa tập trung (VAULT)"),
    ("BINANCE_DEMO", "Khóa Binance Demo (BINANCE_DEMO)"),
)


def _get_settings_service(request: Request) -> SettingsAdminService:
    service = cast(
        SettingsAdminService | None,
        getattr(request.app.state, "settings_admin_service", None),
    )
    if service is None:
        raise HTTPException(status_code=503, detail="Dịch vụ cấu hình workspace chưa sẵn sàng.")
    return service


def _get_sessions(request: Request) -> async_sessionmaker[AsyncSession]:
    sessions = cast(
        async_sessionmaker[AsyncSession] | None,
        getattr(request.app.state, "db_session_factory", None)
        or getattr(request.app.state, "session_factory", None),
    )
    if sessions is None:
        raise HTTPException(status_code=503, detail="Cơ sở dữ liệu chưa sẵn sàng.")
    return sessions


def _parse_optional_uuid(raw_value: str) -> UUID | None:
    cleaned = raw_value.strip()
    if not cleaned:
        return None
    return UUID(cleaned)


async def _render_settings_page(
    request: Request,
    identity: AuthIdentity,
    *,
    notice: str | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    service = _get_settings_service(request)
    current = await service.get_current(identity.principal)
    versions = await service.list_versions(identity.principal)
    csrf_token = await issue_admin_csrf_token(request)
    can_write = authorize(identity.principal, Permission.SETTINGS_WRITE)
    return _templates(request).TemplateResponse(
        request=request,
        name="admin/settings.html",
        context={
            "identity": identity,
            "csrf_token": csrf_token,
            "current": current,
            "versions": versions,
            "can_write": can_write,
            "notice": notice,
            "error": error,
            "active_nav": "settings",
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@router.get(
    "/settings",
    dependencies=[
        permission_route(
            Permission.SETTINGS_READ,
            denied_detail="Không đủ quyền xem cấu hình workspace.",
        )
    ],
)
async def settings_page(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Trang xem cấu hình gốc WorkspaceSettings và vòng đời phiên bản."""
    return await _render_settings_page(request, identity)


@router.post(
    "/settings/drafts",
    dependencies=[
        permission_route(
            Permission.SETTINGS_WRITE,
            csrf=CsrfMode.FORM,
            denied_detail="Không đủ quyền tạo bản nháp cấu hình.",
        )
    ],
)
async def create_settings_draft_form(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Tạo bản nháp mới sao chép từ phiên bản cấu hình đang hiệu lực."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    try:
        parent_id = _parse_optional_uuid(values.get("expected_parent_version_id", ""))
    except ValueError:
        return await _render_settings_page(
            request, identity, status_code=422, error="ID phiên bản cha không hợp lệ."
        )
    service = _get_settings_service(request)
    try:
        created = await service.create_draft(
            identity.principal,
            settings=None,
            expected_parent_version_id=parent_id,
        )
    except SettingsAdminError as exc:
        return await _render_settings_page(
            request, identity, status_code=exc.status_code, error=exc.message
        )
    return await _render_settings_page(
        request,
        identity,
        notice=f"Đã tạo bản nháp cấu hình v{created.get('version', '?')}.",
    )


@router.post(
    "/settings/versions/{version_id}/propose",
    dependencies=[
        permission_route(
            Permission.SETTINGS_WRITE,
            csrf=CsrfMode.FORM,
            denied_detail="Không đủ quyền đề xuất bản nháp cấu hình.",
        )
    ],
)
async def propose_settings_draft_form(
    version_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Chuyển bản nháp cấu hình sang trạng thái chờ duyệt (PROPOSED)."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    reason = values.get("reason", "").strip()
    try:
        expected_revision = int(values.get("expected_revision", "0"))
    except ValueError:
        return await _render_settings_page(
            request, identity, status_code=422, error="Revision không hợp lệ."
        )
    if len(reason) < 3:
        return await _render_settings_page(
            request, identity, status_code=422, error="Vui lòng nhập lý do tối thiểu 3 ký tự."
        )
    service = _get_settings_service(request)
    try:
        await service.propose_draft(
            identity.principal,
            draft_id=version_id,
            expected_revision=expected_revision,
            reason=reason,
        )
    except SettingsAdminError as exc:
        return await _render_settings_page(
            request, identity, status_code=exc.status_code, error=exc.message
        )
    return await _render_settings_page(
        request, identity, notice="Đã gửi đề xuất phiên bản cấu hình."
    )


@router.post(
    "/settings/versions/{version_id}/publish",
    dependencies=[
        permission_route(
            Permission.SETTINGS_WRITE,
            csrf=CsrfMode.FORM,
            denied_detail="Không đủ quyền phát hành cấu hình.",
        )
    ],
)
async def publish_settings_version_form(
    version_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Phát hành phiên bản cấu hình (bắt buộc approval_id khi có thay đổi rủi ro/chế độ)."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    reason = values.get("reason", "").strip()
    try:
        expected_revision = int(values.get("expected_revision", "0"))
        approval_id = _parse_optional_uuid(values.get("approval_id", ""))
    except ValueError:
        return await _render_settings_page(
            request, identity, status_code=422, error="Revision hoặc approval_id không hợp lệ."
        )
    if len(reason) < 3:
        return await _render_settings_page(
            request,
            identity,
            status_code=422,
            error="Vui lòng nhập lý do phát hành tối thiểu 3 ký tự.",
        )
    service = _get_settings_service(request)
    try:
        published = await service.publish_draft(
            identity.principal,
            draft_id=version_id,
            expected_revision=expected_revision,
            approval_id=approval_id,
            reason=reason,
        )
    except SettingsAdminError as exc:
        return await _render_settings_page(
            request, identity, status_code=exc.status_code, error=exc.message
        )
    return await _render_settings_page(
        request,
        identity,
        notice=f"Đã phát hành cấu hình v{published.get('version', '?')}.",
    )


@router.post(
    "/settings/versions/{version_number}/rollback",
    dependencies=[
        permission_route(
            Permission.SETTINGS_WRITE,
            csrf=CsrfMode.FORM,
            denied_detail="Không đủ quyền khôi phục cấu hình.",
        )
    ],
)
async def rollback_settings_version_form(
    version_number: int,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Khôi phục về phiên bản cấu hình trước (kiểm tra approval SEC-21 khi cần)."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    reason = values.get("reason", "").strip()
    try:
        approval_id = _parse_optional_uuid(values.get("approval_id", ""))
    except ValueError:
        return await _render_settings_page(
            request,
            identity,
            status_code=422,
            error="approval_id không hợp lệ.",
        )
    if len(reason) < 3:
        return await _render_settings_page(
            request,
            identity,
            status_code=422,
            error="Vui lòng nhập lý do khôi phục tối thiểu 3 ký tự.",
        )
    service = _get_settings_service(request)
    try:
        rolled = await service.rollback(
            identity.principal,
            version=version_number,
            approval_id=approval_id,
            reason=reason,
        )
    except SettingsAdminError as exc:
        return await _render_settings_page(
            request, identity, status_code=exc.status_code, error=exc.message
        )
    return await _render_settings_page(
        request,
        identity,
        notice=f"Đã khôi phục cấu hình sang phiên bản mới v{rolled.get('version', '?')}.",
    )


async def _list_secret_references(
    request: Request,
    workspace_id: UUID,
) -> list[dict[str, Any]]:
    web_service = getattr(request.app.state, "secret_admin_web_service", None)
    if web_service is not None:
        return list(await web_service.list_secret_references(workspace_id))

    sessions = _get_sessions(request)
    async with UnitOfWork(sessions, workspace_id=workspace_id) as unit:
        rows = (
            await unit.session.scalars(
                select(SecretReference)
                .where(SecretReference.workspace_id == workspace_id)
                .order_by(SecretReference.created_at.desc())
            )
        ).all()
    return [
        {
            "id": str(row.id),
            "provider": str(row.provider),
            "reference_key": str(row.reference_key),
            "status": str(row.status),
            "created_at_text": local_minute(row.created_at),
        }
        for row in rows
    ]


async def _render_secrets_page(
    request: Request,
    identity: AuthIdentity,
    *,
    notice: str | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    if Role.OWNER not in identity.principal.roles and not authorize(
        identity.principal, Permission.SECRET_WRITE
    ):
        raise HTTPException(
            status_code=403,
            detail="Chỉ Owner hoặc quyền secret:write mới được quản lý tham chiếu khóa bí mật.",
        )
    secrets_list = await _list_secret_references(request, identity.principal.workspace_id)
    csrf_token = await issue_admin_csrf_token(request)
    return _templates(request).TemplateResponse(
        request=request,
        name="admin/secrets.html",
        context={
            "identity": identity,
            "csrf_token": csrf_token,
            "secrets": secrets_list,
            "provider_choices": _SECRET_PROVIDERS,
            "notice": notice,
            "error": error,
            "active_nav": "secrets",
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@router.get(
    "/secrets",
    dependencies=[
        permission_route(
            Permission.SECRET_WRITE,
            denied_detail="Không đủ quyền quản lý tham chiếu khóa bí mật.",
        )
    ],
)
async def secrets_page(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Trang quản lý tham chiếu khóa bí mật (chỉ hiển thị metadata, không render secret)."""
    return await _render_secrets_page(request, identity)


@router.post(
    "/secrets",
    dependencies=[
        permission_route(
            Permission.SECRET_WRITE,
            csrf=CsrfMode.FORM,
            denied_detail="Không đủ quyền tạo tham chiếu khóa bí mật.",
        )
    ],
)
async def create_secret_reference_form(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Tạo tham chiếu secret mới (chỉ lưu provider + reference_key, không lưu plaintext)."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    provider = values.get("provider", "").strip().upper()
    reference_key = values.get("reference_key", "").strip()
    reason = values.get("reason", "").strip()
    if not provider or len(provider) > 32 or not reference_key or len(reference_key) > 240:
        return await _render_secrets_page(
            request,
            identity,
            status_code=422,
            error="Provider hoặc mã tham chiếu không hợp lệ.",
        )
    if len(reason) < 3:
        return await _render_secrets_page(
            request, identity, status_code=422, error="Lý do phải có tối thiểu 3 ký tự."
        )
    try:
        _require_recent_mfa(identity.principal)
    except HTTPException as exc:
        return await _render_secrets_page(
            request, identity, status_code=exc.status_code, error=str(exc.detail)
        )

    web_service = getattr(request.app.state, "secret_admin_web_service", None)
    if web_service is not None:
        await web_service.create_secret_reference(
            identity.principal,
            provider=provider,
            reference_key=reference_key,
            reason=reason,
        )
        return await _render_secrets_page(
            request,
            identity,
            notice=f"Đã tạo tham chiếu khóa {provider}:{reference_key}.",
        )

    sessions = _get_sessions(request)
    async with UnitOfWork(
        sessions,
        workspace_id=identity.principal.workspace_id,
        actor_membership_id=identity.principal.membership_id,
    ) as unit:
        row = SecretReference(
            workspace_id=identity.principal.workspace_id,
            provider=provider,
            reference_key=reference_key,
            status="ACTIVE",
        )
        unit.session.add(row)
        await unit.session.flush()
        digest = hashlib.sha256(f"{provider}:{reference_key}".encode()).hexdigest()[:16]
        unit.session.add(
            AuditEvent(
                workspace_id=identity.principal.workspace_id,
                actor_membership_id=identity.principal.membership_id,
                action="secret.reference_created",
                target_type="secret_reference",
                target_id=row.id,
                reason=reason,
                after_hash=digest,
            )
        )
    return await _render_secrets_page(
        request,
        identity,
        notice=f"Đã tạo tham chiếu khóa {provider}:{reference_key}.",
    )


@router.post(
    "/secrets/{secret_reference_id}/rotate",
    dependencies=[
        permission_route(
            Permission.SECRET_WRITE,
            csrf=CsrfMode.FORM,
            denied_detail="Không đủ quyền xoay tham chiếu khóa bí mật.",
        )
    ],
)
async def rotate_secret_reference_form(
    secret_reference_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Xoay tham chiếu khóa bí mật sang khóa mới qua SecretRotationService."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    new_reference_key = values.get("new_reference_key", "").strip()
    new_provider = values.get("new_provider", "").strip().upper() or None
    reason = values.get("reason", "").strip()
    if not new_reference_key or len(reason) < 3:
        return await _render_secrets_page(
            request,
            identity,
            status_code=422,
            error="Cần nhập mã tham chiếu mới và lý do tối thiểu 3 ký tự.",
        )
    try:
        _require_recent_mfa(identity.principal)
    except HTTPException as exc:
        return await _render_secrets_page(
            request, identity, status_code=exc.status_code, error=str(exc.detail)
        )

    web_service = getattr(request.app.state, "secret_admin_web_service", None)
    if web_service is not None:
        try:
            await web_service.rotate_secret(
                identity.principal,
                secret_reference_id=secret_reference_id,
                new_reference_key=new_reference_key,
                new_provider=new_provider,
                reason=reason,
            )
        except (LookupError, PermissionError, ValueError) as exc:
            code = (
                404
                if isinstance(exc, LookupError)
                else (403 if isinstance(exc, PermissionError) else 422)
            )
            return await _render_secrets_page(request, identity, status_code=code, error=str(exc))
        return await _render_secrets_page(
            request,
            identity,
            notice=f"Đã xoay tham chiếu khóa sang {new_reference_key}.",
        )

    sessions = _get_sessions(request)
    detector = getattr(request.app.state, "security_anomaly_detector", None)
    service = SecretRotationService(sessions=sessions, anomaly_detector=detector)
    with request_security_audit_scope(request):
        try:
            rotated = await service.rotate_secret(
                identity.principal,
                secret_reference_id=secret_reference_id,
                new_reference_key=new_reference_key,
                reason=reason,
                new_provider=new_provider,
            )
        except LookupError as exc:
            return await _render_secrets_page(request, identity, status_code=404, error=str(exc))
        except PermissionError as exc:
            return await _render_secrets_page(request, identity, status_code=403, error=str(exc))
        except ValueError as exc:
            return await _render_secrets_page(request, identity, status_code=422, error=str(exc))

    return await _render_secrets_page(
        request,
        identity,
        notice=f"Đã xoay tham chiếu khóa sang {rotated.new_reference_key}.",
    )
