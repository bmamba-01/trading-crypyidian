"""HTTP API inbox và giao diện HTML phê duyệt độc lập theo scope (SEC-21/Task3)."""

from __future__ import annotations

from typing import Annotated, Any, NoReturn, cast
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from trading_bot.adapters.database.models import (
    ApprovalRequest,
    BotInstance,
    WorkspaceSettingsVersion,
)
from trading_bot.adapters.database.repositories.approval_requests import ApprovalRequestRepository
from trading_bot.admin.approval_schemas import (
    ApprovalCancelRequest,
    ApprovalDecisionRequest,
    ApprovalDetailResponse,
    ApprovalListResponse,
    ApprovalSummaryItem,
    CreateApprovalRequest,
)
from trading_bot.admin.approval_service import (
    ApprovalError,
    ApprovalRequestSnapshot,
    ApprovalService,
    ApprovalTarget,
)
from trading_bot.admin.web_router import AdminHTMLRoute, _auth_service, _templates
from trading_bot.application.outbox import UnitOfWork
from trading_bot.auth.action_challenge import (
    ActionChallengeError,
    StepUpProof,
    extract_step_up_proof,
)
from trading_bot.auth.cookies import read_session_cookie
from trading_bot.auth.policy import Permission, Principal, Role, authorize
from trading_bot.auth.route_policy import CsrfMode, permission_route
from trading_bot.auth.router import current_identity, require_csrf
from trading_bot.auth.service import AuthIdentity
from trading_bot.domain.approvals import (
    ApprovalPolicy,
    ApprovalStatus,
    redact_sensitive_fields,
)

api_router = APIRouter(prefix="/api/v1/approvals", tags=["approvals"])
html_router = APIRouter(prefix="/admin", tags=["admin web"], route_class=AdminHTMLRoute)

_APPROVAL_READ_POLICY = permission_route(
    Permission.WORKSPACE_READ,
    denied_detail="Không đủ quyền xem danh sách phê duyệt",
)
_APPROVAL_WRITE_POLICY = permission_route(
    Permission.WORKSPACE_READ,
    csrf=CsrfMode.HEADER,
    denied_detail="Không đủ quyền thao tác yêu cầu phê duyệt",
)


def get_approval_service(request: Request) -> ApprovalService:
    service = cast(
        ApprovalService | None,
        getattr(request.app.state, "approval_service", None),
    )
    if service is None:
        raise HTTPException(status_code=503, detail="Dịch vụ phê duyệt chưa sẵn sàng")
    return service


def get_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    factory = cast(
        async_sessionmaker[AsyncSession] | None,
        getattr(request.app.state, "session_factory", None),
    )
    if factory is None:
        raise HTTPException(status_code=503, detail="Kết nối cơ sở dữ liệu chưa sẵn sàng")
    return factory


def _raise_approval_error(error: ApprovalError) -> NoReturn:
    raise HTTPException(status_code=error.status_code, detail=error.as_detail()) from error


def _can_actor_decide(
    actor: Principal,
    *,
    status: str,
    action: str,
    requested_by: UUID,
    requested_by_user_id: UUID | None,
) -> bool:
    if status != ApprovalStatus.PENDING.value:
        return False
    if actor.membership_id == requested_by:
        return False
    if requested_by_user_id is not None and actor.user_id == requested_by_user_id:
        return False
    if not ApprovalPolicy.is_allowed_action(action):
        return False
    capability = ApprovalPolicy.checker_capability(action)
    try:
        perm = Permission(capability)
    except ValueError:
        return False
    return authorize(actor, perm)


def _can_actor_cancel(
    actor: Principal,
    *,
    status: str,
    requested_by: UUID,
    requested_by_user_id: UUID | None,
) -> bool:
    if status not in {ApprovalStatus.PENDING.value, ApprovalStatus.APPROVED.value}:
        return False
    if actor.membership_id == requested_by:
        return True
    if requested_by_user_id is not None and actor.user_id == requested_by_user_id:
        return True
    return Role.OWNER in actor.roles


def _serialize_summary(
    record: ApprovalRequest | ApprovalRequestSnapshot,
    actor: Principal,
    *,
    bot_id: UUID | None = None,
    trading_account_id: UUID | None = None,
) -> ApprovalSummaryItem:
    rec_bot_id = getattr(record, "bot_id", bot_id)
    rec_account_id = getattr(record, "trading_account_id", trading_account_id)
    return ApprovalSummaryItem(
        id=record.id,
        workspace_id=record.workspace_id,
        bot_id=rec_bot_id,
        trading_account_id=rec_account_id,
        action=record.action,
        environment=record.environment,
        subject_type=record.subject_type,
        subject_id=record.subject_id,
        expected_revision=record.expected_revision,
        status=record.status,
        payload_hash_prefix=record.payload_hash[:12],
        requested_by=record.requested_by,
        decided_by=record.decided_by,
        reason=record.reason,
        decision_reason=record.decision_reason,
        created_at=record.created_at,
        decided_at=record.decided_at,
        expires_at=record.expires_at,
        consumed_at=record.consumed_at,
        can_decide=_can_actor_decide(
            actor,
            status=record.status,
            action=record.action,
            requested_by=record.requested_by,
            requested_by_user_id=record.requested_by_user_id,
        ),
        can_cancel=_can_actor_cancel(
            actor,
            status=record.status,
            requested_by=record.requested_by,
            requested_by_user_id=record.requested_by_user_id,
        ),
    )


def _serialize_detail(
    record: ApprovalRequest | ApprovalRequestSnapshot,
    actor: Principal,
    *,
    bot_id: UUID | None = None,
    trading_account_id: UUID | None = None,
) -> ApprovalDetailResponse:
    summary = _serialize_summary(
        record, actor, bot_id=bot_id, trading_account_id=trading_account_id
    )
    redacted_payload = redact_sensitive_fields(dict(record.canonical_payload or {}))
    return ApprovalDetailResponse(
        **summary.model_dump(),
        payload_hash=record.payload_hash,
        subject_version_id=record.subject_version_id,
        base_version_id=record.base_version_id,
        schema_version=record.schema_version,
        required_approvals=record.required_approvals,
        canonical_payload=redacted_payload if isinstance(redacted_payload, dict) else {},
    )


async def _resolve_server_target(
    sessions: async_sessionmaker[AsyncSession],
    principal: Principal,
    body: CreateApprovalRequest,
) -> ApprovalTarget:
    """Server tự resolve phạm vi và payload từ DB theo resource reference."""
    if not ApprovalPolicy.is_allowed_action(body.action):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "APPROVAL_ACTION_UNSUPPORTED",
                "message": f"Hành động không hợp lệ: {body.action}",
            },
        )
    subject_type = body.subject_type.strip()
    resolved_payload: dict[str, Any] = {
        "subject_type": subject_type,
        "subject_id": str(body.subject_id),
        "expected_revision": body.expected_revision,
    }
    resolved_bot_id = body.bot_id
    resolved_account_id = body.trading_account_id

    async with UnitOfWork(
        sessions,
        workspace_id=principal.workspace_id,
        actor_membership_id=principal.membership_id,
    ) as unit:
        if subject_type == "workspace_settings_version":
            version = await unit.session.scalar(
                select(WorkspaceSettingsVersion).where(
                    WorkspaceSettingsVersion.workspace_id == principal.workspace_id,
                    WorkspaceSettingsVersion.id == body.subject_id,
                )
            )
            if version is None:
                raise HTTPException(
                    status_code=404,
                    detail={
                        "code": "APPROVAL_SUBJECT_NOT_FOUND",
                        "message": "Không tìm thấy phiên bản cấu hình trong workspace.",
                    },
                )
            resolved_payload = {
                "version": version.version,
                "status": version.status,
                "settings": redact_sensitive_fields(dict(version.settings_json or {})),
            }
        elif subject_type == "bot_instance":
            bot = await unit.session.scalar(
                select(BotInstance).where(
                    BotInstance.workspace_id == principal.workspace_id,
                    BotInstance.id == body.subject_id,
                )
            )
            if bot is None:
                raise HTTPException(
                    status_code=404,
                    detail={
                        "code": "APPROVAL_SUBJECT_NOT_FOUND",
                        "message": "Không tìm thấy bot trong workspace.",
                    },
                )
            resolved_bot_id = bot.id
            resolved_account_id = bot.trading_account_id
            resolved_payload = {
                "bot_id": str(bot.id),
                "name": bot.name,
                "environment": getattr(bot, "environment", body.environment.strip().upper()),
                "status": bot.status,
            }

    return ApprovalTarget(
        action=body.action,
        subject_type=subject_type,
        subject_id=body.subject_id,
        environment=body.environment.strip().upper(),
        subject_version_id=body.subject_version_id,
        base_version_id=body.base_version_id,
        expected_revision=body.expected_revision,
        bot_id=resolved_bot_id,
        trading_account_id=resolved_account_id,
        payload=resolved_payload,
    )


async def _list_inbox(
    sessions: async_sessionmaker[AsyncSession],
    principal: Principal,
    *,
    status: str | None = None,
    action: str | None = None,
    subject_type: str | None = None,
    bot_id: UUID | None = None,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[ApprovalRequest], int]:
    async with UnitOfWork(
        sessions,
        workspace_id=principal.workspace_id,
        actor_membership_id=principal.membership_id,
    ) as unit:
        stmt = select(ApprovalRequest).where(ApprovalRequest.workspace_id == principal.workspace_id)
        count_stmt = (
            select(func.count())
            .select_from(ApprovalRequest)
            .where(ApprovalRequest.workspace_id == principal.workspace_id)
        )
        if status:
            stmt = stmt.where(ApprovalRequest.status == status)
            count_stmt = count_stmt.where(ApprovalRequest.status == status)
        if action:
            stmt = stmt.where(ApprovalRequest.action == action)
            count_stmt = count_stmt.where(ApprovalRequest.action == action)
        if subject_type:
            stmt = stmt.where(ApprovalRequest.subject_type == subject_type)
            count_stmt = count_stmt.where(ApprovalRequest.subject_type == subject_type)
        if bot_id is not None:
            stmt = stmt.where(ApprovalRequest.bot_id == bot_id)
            count_stmt = count_stmt.where(ApprovalRequest.bot_id == bot_id)

        total = int((await unit.session.scalar(count_stmt)) or 0)
        rows = (
            await unit.session.scalars(
                stmt.order_by(ApprovalRequest.created_at.desc(), ApprovalRequest.id.desc())
                .limit(limit)
                .offset(offset)
            )
        ).all()
        return list(rows), total


@api_router.post("", status_code=201, dependencies=[_APPROVAL_WRITE_POLICY])
async def create_approval(
    body: CreateApprovalRequest,
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(require_csrf)],
) -> ApprovalDetailResponse:
    service = get_approval_service(request)
    sessions = get_session_factory(request)
    response.headers["Cache-Control"] = "no-store"
    target = await _resolve_server_target(sessions, identity.principal, body)
    try:
        created = await service.create_request(identity.principal, target, body.reason)
    except ApprovalError as error:
        _raise_approval_error(error)
    return _serialize_detail(
        created,
        identity.principal,
        bot_id=target.bot_id,
        trading_account_id=target.trading_account_id,
    )


@api_router.get("", dependencies=[_APPROVAL_READ_POLICY])
async def list_approvals(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    status: str | None = Query(default=None),
    action: str | None = Query(default=None),
    subject_type: str | None = Query(default=None),
    bot_id: Annotated[UUID | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ApprovalListResponse:
    sessions = get_session_factory(request)
    response.headers["Cache-Control"] = "no-store"
    rows, total = await _list_inbox(
        sessions,
        identity.principal,
        status=status,
        action=action,
        subject_type=subject_type,
        bot_id=bot_id,
        limit=limit,
        offset=offset,
    )
    items = [_serialize_summary(row, identity.principal) for row in rows]
    return ApprovalListResponse(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
        has_more=(offset + len(items)) < total,
    )


@api_router.get("/{approval_id}", dependencies=[_APPROVAL_READ_POLICY])
async def get_approval_detail(
    approval_id: UUID,
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> ApprovalDetailResponse:
    sessions = get_session_factory(request)
    response.headers["Cache-Control"] = "no-store"
    async with UnitOfWork(
        sessions,
        workspace_id=identity.principal.workspace_id,
        actor_membership_id=identity.principal.membership_id,
    ) as unit:
        repo = ApprovalRequestRepository(unit)
        record = await repo.get_by_id(
            workspace_id=identity.principal.workspace_id, approval_id=approval_id
        )
        if record is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "APPROVAL_NOT_FOUND", "message": "Không tìm thấy yêu cầu."},
            )
        return _serialize_detail(record, identity.principal)


@api_router.post("/{approval_id}/decision", dependencies=[_APPROVAL_WRITE_POLICY])
async def decide_approval(
    approval_id: UUID,
    body: ApprovalDecisionRequest,
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(require_csrf)],
) -> ApprovalDetailResponse:
    service = get_approval_service(request)
    response.headers["Cache-Control"] = "no-store"

    proof: StepUpProof | None = None
    try:
        proof = extract_step_up_proof(request)
    except ActionChallengeError as error:
        raise HTTPException(status_code=error.status_code, detail=error.as_detail()) from error
    if proof is None and body.challenge_id is not None:
        proof = StepUpProof(
            challenge_id=body.challenge_id,
            code=body.code,
            step_up_token=body.step_up_token,
        )

    try:
        decided = await service.decide_request(
            identity.principal,
            approval_id,
            body.decision,
            body.reason,
            challenge_id=body.challenge_id,
            step_up=proof,
        )
    except ApprovalError as error:
        _raise_approval_error(error)
    except ActionChallengeError as error:
        raise HTTPException(status_code=error.status_code, detail=error.as_detail()) from error

    return _serialize_detail(decided, identity.principal)


@api_router.post("/{approval_id}/cancel", dependencies=[_APPROVAL_WRITE_POLICY])
async def cancel_approval(
    approval_id: UUID,
    body: ApprovalCancelRequest,
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(require_csrf)],
) -> ApprovalDetailResponse:
    service = get_approval_service(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        cancelled = await service.cancel_request(identity.principal, approval_id, body.reason)
    except ApprovalError as error:
        _raise_approval_error(error)
    return _serialize_detail(cancelled, identity.principal)


@html_router.get("/approvals", response_class=HTMLResponse, dependencies=[_APPROVAL_READ_POLICY])
async def approvals_page(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    status: str | None = Query(default=None),
    subject_type: str | None = Query(default=None),
    selected_id: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> HTMLResponse:
    sessions = get_session_factory(request)
    rows, total = await _list_inbox(
        sessions,
        identity.principal,
        status=status,
        subject_type=subject_type,
        limit=limit,
        offset=offset,
    )
    items = [_serialize_summary(row, identity.principal) for row in rows]
    parsed_selected_id: UUID | None = None
    if selected_id and selected_id.strip():
        try:
            parsed_selected_id = UUID(selected_id.strip())
        except ValueError as error:
            raise HTTPException(
                status_code=422, detail="selected_id phải là UUID hợp lệ."
            ) from error
    selected_detail: ApprovalDetailResponse | None = None
    if parsed_selected_id is not None:
        async with UnitOfWork(
            sessions,
            workspace_id=identity.principal.workspace_id,
            actor_membership_id=identity.principal.membership_id,
        ) as unit:
            repo = ApprovalRequestRepository(unit)
            rec = await repo.get_by_id(
                workspace_id=identity.principal.workspace_id, approval_id=parsed_selected_id
            )
            if rec is not None:
                selected_detail = _serialize_detail(rec, identity.principal)
    elif rows:
        selected_detail = _serialize_detail(rows[0], identity.principal)

    csrf_token = await _auth_service(request).issue_csrf_token(read_session_cookie(request))
    response = _templates(request).TemplateResponse(
        request,
        "admin/approvals.html",
        {
            "identity": identity,
            "csrf_token": csrf_token,
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": (offset + len(items)) < total,
            "filter_status": status or "",
            "filter_subject_type": subject_type or "",
            "selected": selected_detail,
        },
    )
    response.headers["Cache-Control"] = "no-store"
    return response


__all__ = ["api_router", "html_router"]
