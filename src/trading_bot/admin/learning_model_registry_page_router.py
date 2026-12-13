"""Trang quản trị tiếng Việt cho registry mô hình WP06."""

from __future__ import annotations

import asyncio
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from trading_bot.admin.learning_model_registry_router import _facade
from trading_bot.admin.web_router import AdminHTMLRoute, _auth_service, _templates
from trading_bot.auth.cookies import read_session_cookie
from trading_bot.auth.policy import Permission
from trading_bot.auth.route_policy import permission_route
from trading_bot.auth.router import current_identity
from trading_bot.auth.service import AuthIdentity
from trading_bot.domain.learning.model_registry import LearningModelRegistryState

router = APIRouter(tags=["admin web"], route_class=AdminHTMLRoute)

_STATE_LABELS = {
    "draft": "Bản nháp",
    "evaluated": "Đã đánh giá · chờ duyệt",
    "rejected": "Đã từ chối",
    "paper_active": "Đang được chọn cho PAPER",
    "retired": "Đã ngừng sử dụng",
}


_ACTION_LABELS = {
    "register": "Đăng ký artifact",
    "evaluate": "Gắn báo cáo đánh giá",
    "approve": "Duyệt mô hình",
    "reject": "Từ chối mô hình",
    "activate": "Chọn cho PAPER",
    "rollback": "Khôi phục PAPER",
    "retire": "Ngừng sử dụng",
}


@router.get(
    "/admin/learning/models",
    dependencies=[
        permission_route(
            Permission.LEARNING_MODEL_READ,
            denied_detail="Không đủ quyền xem registry mô hình.",
        )
    ],
)
async def learning_model_registry_page(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    artifact_id: str | None = None,
    page: int = Query(default=1, ge=1, le=100_000),
) -> Response:
    """Hiển thị metadata registry và các thao tác đã được API quản trị bảo vệ."""
    response.headers["Cache-Control"] = "no-store"
    parsed_artifact_id: UUID | None = None
    if artifact_id and artifact_id.strip():
        try:
            parsed_artifact_id = UUID(artifact_id.strip())
        except ValueError as error:
            raise HTTPException(
                status_code=422, detail="artifact_id phải là UUID hợp lệ."
            ) from error
    try:
        facade = _facade(request, identity, Permission.LEARNING_MODEL_READ)
        page_size = 20
        total_count, pending_count, pointer, csrf_token = await asyncio.gather(
            facade.count_entries(),
            facade.count_entries(state=LearningModelRegistryState.EVALUATED),
            facade.get_active_pointer(),
            _auth_service(request).issue_csrf_token(read_session_cookie(request)),
        )
        page_count = max(1, (total_count + page_size - 1) // page_size)
        page = min(page, page_count)
        entries = await facade.list_entries_page(
            offset=(page - 1) * page_size,
            limit=page_size,
        )
        recent_events = await facade.list_events_for_entries(
            tuple(entry.id for entry in entries),
            per_entry_limit=20,
        )
        events_by_entry = {
            entry.id: tuple(
                {
                    "event": event,
                    "action_label": _ACTION_LABELS.get(
                        event.action.value, "Thao tác chưa nhận diện"
                    ),
                    "from_label": (
                        _STATE_LABELS.get(event.from_state.value, "Trạng thái chưa nhận diện")
                        if event.from_state
                        else "Chưa đăng ký"
                    ),
                    "to_label": _STATE_LABELS.get(
                        event.to_state.value, "Trạng thái chưa nhận diện"
                    ),
                }
                for event in recent_events.get(entry.id, ())
            )
            for entry in entries
        }
    except HTTPException:
        raise
    except (PermissionError, LookupError, ValueError) as error:
        raise HTTPException(
            status_code=403, detail="Không đủ quyền xem registry mô hình."
        ) from error

    return _templates(request).TemplateResponse(
        request=request,
        name="admin/learning_model_registry.html",
        context={
            "identity": identity,
            "csrf_token": csrf_token,
            "artifact_id": parsed_artifact_id,
            "page": page,
            "page_size": page_size,
            "page_count": page_count,
            "total_count": total_count,
            "pending_count": pending_count,
            "events_by_entry": events_by_entry,
            "entries": tuple(
                {
                    "entry": entry,
                    "state_label": _STATE_LABELS.get(
                        entry.state.value, "Trạng thái chưa nhận diện"
                    ),
                }
                for entry in entries
            ),
            "active_pointer": pointer,
        },
    )


__all__ = ["router"]
