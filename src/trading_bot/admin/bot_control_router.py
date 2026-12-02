"""HTTP API điều khiển vận hành bot (MB-07a, ruling 31–34).

Router chỉ lo phiên/CSRF, validate body, header và ánh xạ mã lỗi; quyền, MFA, L1, guard phẳng và
audit nằm trong `BotOperationsService` (dùng chung với Telegram) và `BotRuntimeControlService`
của MB-05. Body lỗi `{"detail": {"code", "message"}}` không chứa dữ liệu của bot ngoài scope.
"""

from typing import Annotated, NoReturn, cast
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from trading_bot.admin.approval_service import ApprovalError
from trading_bot.application.bot_lifecycle_guard import BotNotFlatError
from trading_bot.application.bot_operations import BotOperationsService, PrincipalBotOperations
from trading_bot.application.bot_runtime_control import BotRuntimeControlError
from trading_bot.application.flatten_all import FlattenAllError, FlattenAllService
from trading_bot.auth.action_challenge import ActionChallengeError, http_step_up_scope
from trading_bot.auth.bot_policy import BotPermission
from trading_bot.auth.policy import Permission
from trading_bot.auth.route_policy import (
    BotScopePolicy,
    CsrfMode,
    EnforcementMode,
    bot_scoped_route,
    owner_route,
    permission_route,
)
from trading_bot.auth.router import current_identity, require_csrf
from trading_bot.auth.service import AuthIdentity
from trading_bot.domain.execution.runtime_control import BotControlResult, WorkspaceControlResult

router = APIRouter(prefix="/api/v1", tags=["bot operations"])

_ERRORS: dict[str, tuple[int, str]] = {
    "BOT_NOT_FOUND": (404, "Không tìm thấy bot."),
    "CONTROL_PERMISSION_DENIED": (403, "Không đủ quyền cho thao tác này."),
    "RECENT_MFA_REQUIRED": (403, "Cần xác thực MFA gần đây."),
    "CONTROL_REASON_REQUIRED": (422, "Cần lý do (1–500 ký tự)."),
    "CONTROL_REVISION_CONFLICT": (409, "Trạng thái control đã thay đổi; hãy tải lại."),
    "CONTROL_REVISION_REQUIRED": (409, "Cần expected_revision của trạng thái hiện hành."),
    "BOT_NOT_FLAT": (
        409,
        "Bot còn vị thế, lệnh chưa khớp hoặc reservation; hãy pause tới khi phẳng.",
    ),
    "BOT_ENABLE_NOT_READY": (
        409,
        "Bot chưa sẵn sàng để bật; cần đối soát runtime, incident, config và workspace.",
    ),
    "BOT_ENABLE_ACCOUNT_STATE_INVALID": (409, "Account/bot không ở trạng thái PAPER DISABLED."),
    "BOT_ENABLE_WORKSPACE_KILLED": (409, "Workspace đang bị kill."),
    "BOT_ENABLE_RECONCILIATION_REQUIRED": (409, "Runtime chưa hoàn tất đối soát."),
    "BOT_ENABLE_OPEN_INCIDENT": (409, "Bot còn incident chưa xử lý."),
    "BOT_ENABLE_CONFIG_REQUIRED": (409, "Bot chưa có cấu hình PUBLISHED."),
    "RUNTIME_CONTROL_UNAVAILABLE": (503, "Control plane tạm thời không phản hồi; hãy thử lại."),
}


class ControlReasonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=500)


class ControlResumeRequest(ControlReasonRequest):
    expected_revision: int = Field(ge=1)
    approval_id: UUID | None = None


class ControlEnableRequest(ControlReasonRequest):
    approval_id: UUID | None = None


class FlattenPreviewRequest(ControlReasonRequest):
    pass


class FlattenConfirmRequest(ControlReasonRequest):
    preview_id: UUID
    preview_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    idempotency_key: str = Field(min_length=1, max_length=128)
    approval_id: UUID | None = None


def error_status(code: str) -> int:
    """Mã HTTP ổn định theo reason code; mã lạ là xung đột trạng thái (409)."""
    if code == "STEP_UP_SERVICE_UNAVAILABLE":
        return 503
    if code in {"STEP_UP_TTL_INVALID", "STEP_UP_PAYLOAD_INVALID", "STEP_UP_ACTION_INVALID"}:
        return 422
    if code.startswith("STEP_UP_"):
        return 403
    return _ERRORS.get(code, (409, ""))[0]


def _raise(error: BotRuntimeControlError | BotNotFlatError) -> NoReturn:
    code = error.reason_code
    if code.startswith("STEP_UP_"):
        status = error_status(code)
        message = "Xác thực step-up theo hành động không hợp lệ hoặc đã hết hạn."
    else:
        status, message = _ERRORS.get(code, (409, "Thao tác bị từ chối."))
    detail: dict[str, object] = {"code": code, "message": message}
    if isinstance(error, BotNotFlatError) and code == "BOT_NOT_FLAT":
        detail |= {
            "open_positions": error.open_positions,
            "open_orders": error.open_orders,
            "held_reservations": error.held_reservations,
        }
    raise HTTPException(status_code=status, detail=detail) from None


def _flatten_service(request: Request) -> FlattenAllService:
    service = cast(
        FlattenAllService | None, getattr(request.app.state, "flatten_all_service", None)
    )
    if service is None:
        raise HTTPException(status_code=503, detail="Dịch vụ flatten chưa sẵn sàng")
    return service


def _raise_flatten(error: FlattenAllError) -> NoReturn:
    code = error.reason_code
    status_code = (
        503
        if code in {"FLATTEN_SNAPSHOT_UNAVAILABLE", "STEP_UP_SERVICE_UNAVAILABLE"}
        else 422
        if code
        in {
            "CONTROL_REASON_REQUIRED",
            "FLATTEN_IDEMPOTENCY_KEY_REQUIRED",
            "STEP_UP_TTL_INVALID",
            "STEP_UP_PAYLOAD_INVALID",
            "STEP_UP_ACTION_INVALID",
        }
        else 403
        if code in {"CONTROL_PERMISSION_DENIED", "RECENT_MFA_REQUIRED"}
        or code.startswith("STEP_UP_")
        else 404
        if code in {"FLATTEN_PREVIEW_NOT_FOUND", "FLATTEN_OPERATION_NOT_FOUND"}
        else 409
    )
    raise HTTPException(
        status_code=status_code,
        detail={"code": code, "message": "Thao tác flatten-all bị từ chối."},
    ) from None


def _operations(request: Request, identity: AuthIdentity) -> PrincipalBotOperations:
    service = cast(
        BotOperationsService | None, getattr(request.app.state, "bot_operations_service", None)
    )
    if service is None:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "SERVICE_UNAVAILABLE",
                "message": "Dịch vụ vận hành bot chưa sẵn sàng.",
            },
        )
    return service.for_principal(identity.principal)


def _bot_control(result: BotControlResult) -> dict[str, object]:
    return {
        "control": {
            "bot_id": str(result.bot_id),
            "entry_state": result.entry_state.value,
            "revision": result.revision,
            "changed": result.changed,
        }
    }


def _workspace_control(result: WorkspaceControlResult) -> dict[str, object]:
    return {
        "control": {
            "workspace_id": str(result.workspace_id),
            "kill_state": result.kill_state.value,
            "revision": result.revision,
            "changed": result.changed,
        }
    }


@router.get(
    "/workspace/runtime",
    dependencies=[
        permission_route(
            Permission.WORKSPACE_READ,
            bot_scope=BotScopePolicy(BotPermission.READ, param_name=None, param_location="service"),
        )
    ],
)
async def workspace_runtime(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> dict[str, object]:
    operations = _operations(request, identity)
    response.headers["Cache-Control"] = "no-store"
    try:
        return {"workspace": (await operations.workspace_status()).as_dict()}
    except BotRuntimeControlError as error:
        _raise(error)


@router.get(
    "/bots/{bot_id}/runtime",
    dependencies=[bot_scoped_route(BotPermission.READ)],
)
async def bot_runtime(
    bot_id: UUID,
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> dict[str, object]:
    operations = _operations(request, identity)
    response.headers["Cache-Control"] = "no-store"
    try:
        return {"bot": (await operations.bot_status(bot_id)).as_dict()}
    except BotRuntimeControlError as error:
        _raise(error)


@router.post(
    "/bots/{bot_id}/runtime/pause",
    dependencies=[
        bot_scoped_route(
            BotPermission.RUNTIME_PAUSE,
            csrf=CsrfMode.HEADER,
            enforcement=EnforcementMode.SERVICE_AUDITED,
        )
    ],
)
async def pause_bot(
    bot_id: UUID,
    body: ControlReasonRequest,
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(require_csrf)],
) -> dict[str, object]:
    operations = _operations(request, identity)
    response.headers["Cache-Control"] = "no-store"
    try:
        return _bot_control(await operations.pause_bot(bot_id, body.reason))
    except BotRuntimeControlError as error:
        _raise(error)


@router.post(
    "/bots/{bot_id}/runtime/resume",
    dependencies=[
        bot_scoped_route(
            BotPermission.RUNTIME_RESUME,
            csrf=CsrfMode.HEADER,
            enforcement=EnforcementMode.SERVICE_AUDITED,
        )
    ],
)
async def resume_bot(
    bot_id: UUID,
    body: ControlResumeRequest,
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(require_csrf)],
) -> dict[str, object]:
    operations = _operations(request, identity)
    response.headers["Cache-Control"] = "no-store"
    try:
        with http_step_up_scope(request):
            if body.approval_id is not None:
                resumed = await operations.resume_bot(
                    bot_id,
                    body.reason,
                    body.expected_revision,
                    approval_id=body.approval_id,
                )
            else:
                resumed = await operations.resume_bot(bot_id, body.reason, body.expected_revision)
            return _bot_control(resumed)
    except ApprovalError as error:
        raise HTTPException(status_code=error.status_code, detail=error.as_detail()) from error
    except ActionChallengeError as error:
        raise HTTPException(status_code=error.status_code, detail=error.as_detail()) from error
    except BotRuntimeControlError as error:
        _raise(error)


@router.post(
    "/bots/{bot_id}/disable",
    dependencies=[owner_route(csrf=CsrfMode.HEADER, enforcement=EnforcementMode.SERVICE_AUDITED)],
)
async def disable_bot(
    bot_id: UUID,
    body: ControlReasonRequest,
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(require_csrf)],
) -> dict[str, object]:
    operations = _operations(request, identity)
    response.headers["Cache-Control"] = "no-store"
    try:
        return {"bot": (await operations.disable_bot(bot_id, body.reason)).as_dict()}
    except (BotRuntimeControlError, BotNotFlatError) as error:
        _raise(error)


@router.post(
    "/bots/{bot_id}/enable",
    dependencies=[owner_route(csrf=CsrfMode.HEADER, enforcement=EnforcementMode.SERVICE_AUDITED)],
)
async def enable_bot(
    bot_id: UUID,
    body: ControlEnableRequest,
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(require_csrf)],
) -> dict[str, object]:
    operations = _operations(request, identity)
    response.headers["Cache-Control"] = "no-store"
    try:
        with http_step_up_scope(request):
            if body.approval_id is not None:
                enabled = await operations.enable_bot(
                    bot_id, body.reason, approval_id=body.approval_id
                )
            else:
                enabled = await operations.enable_bot(bot_id, body.reason)
            return {"bot": enabled.as_dict()}
    except ApprovalError as error:
        raise HTTPException(status_code=error.status_code, detail=error.as_detail()) from error
    except ActionChallengeError as error:
        raise HTTPException(status_code=error.status_code, detail=error.as_detail()) from error
    except BotRuntimeControlError as error:
        _raise(error)


@router.post(
    "/workspace/runtime/kill",
    dependencies=[
        permission_route(
            Permission.WORKSPACE_KILL,
            csrf=CsrfMode.HEADER,
            enforcement=EnforcementMode.SERVICE_AUDITED,
        )
    ],
)
async def kill_workspace(
    body: ControlReasonRequest,
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(require_csrf)],
) -> dict[str, object]:
    operations = _operations(request, identity)
    response.headers["Cache-Control"] = "no-store"
    try:
        return _workspace_control(await operations.kill_workspace(body.reason))
    except BotRuntimeControlError as error:
        _raise(error)


@router.post(
    "/workspace/runtime/release",
    dependencies=[
        permission_route(
            Permission.WORKSPACE_KILL,
            csrf=CsrfMode.HEADER,
            enforcement=EnforcementMode.SERVICE_AUDITED,
        )
    ],
)
async def release_workspace(
    body: ControlResumeRequest,
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(require_csrf)],
) -> dict[str, object]:
    operations = _operations(request, identity)
    response.headers["Cache-Control"] = "no-store"
    try:
        with http_step_up_scope(request):
            if body.approval_id is not None:
                released = await operations.release_workspace(
                    body.reason, body.expected_revision, approval_id=body.approval_id
                )
            else:
                released = await operations.release_workspace(body.reason, body.expected_revision)
            return _workspace_control(released)
    except ApprovalError as error:
        raise HTTPException(status_code=error.status_code, detail=error.as_detail()) from error
    except ActionChallengeError as error:
        raise HTTPException(status_code=error.status_code, detail=error.as_detail()) from error
    except BotRuntimeControlError as error:
        _raise(error)


@router.post(
    "/workspace/flatten/preview",
    dependencies=[owner_route(csrf=CsrfMode.HEADER)],
)
async def flatten_preview(
    body: FlattenPreviewRequest,
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(require_csrf)],
) -> dict[str, object]:
    response.headers["Cache-Control"] = "no-store"
    try:
        preview = (
            await _flatten_service(request)
            .for_principal(identity.principal)
            .create_preview(body.reason)
        )
        return {
            "preview": {
                "id": str(preview.preview_id),
                "preview_hash": preview.preview_hash,
                "snapshot_hash": preview.snapshot_hash,
                "expires_at": preview.expires_at.isoformat(),
                "bot_count": preview.bot_count,
                "position_count": preview.position_count,
                "open_order_count": preview.open_order_count,
            }
        }
    except FlattenAllError as error:
        _raise_flatten(error)


@router.post(
    "/workspace/flatten/confirm",
    dependencies=[owner_route(csrf=CsrfMode.HEADER)],
)
async def flatten_confirm(
    body: FlattenConfirmRequest,
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(require_csrf)],
) -> dict[str, object]:
    response.headers["Cache-Control"] = "no-store"
    try:
        with http_step_up_scope(request):
            principal_flatten = _flatten_service(request).for_principal(identity.principal)
            if body.approval_id is not None:
                result = await principal_flatten.confirm(
                    preview_id=body.preview_id,
                    preview_hash=body.preview_hash,
                    idempotency_key=body.idempotency_key,
                    reason=body.reason,
                    approval_id=body.approval_id,
                )
            else:
                result = await principal_flatten.confirm(
                    preview_id=body.preview_id,
                    preview_hash=body.preview_hash,
                    idempotency_key=body.idempotency_key,
                    reason=body.reason,
                )
        return {
            "operation": {
                "id": str(result.operation_id),
                "status": result.status,
                "created": result.created,
            }
        }
    except ApprovalError as error:
        raise HTTPException(status_code=error.status_code, detail=error.as_detail()) from error
    except ActionChallengeError as error:
        raise HTTPException(status_code=error.status_code, detail=error.as_detail()) from error
    except FlattenAllError as error:
        _raise_flatten(error)
    except BotRuntimeControlError as error:
        _raise(error)


@router.get(
    "/workspace/flatten/operations/{operation_id}",
    dependencies=[owner_route()],
)
async def flatten_operation(
    operation_id: UUID,
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> dict[str, object]:
    response.headers["Cache-Control"] = "no-store"
    try:
        return {
            "operation": await _flatten_service(request)
            .for_principal(identity.principal)
            .get_operation(operation_id)
        }
    except FlattenAllError as error:
        _raise_flatten(error)
