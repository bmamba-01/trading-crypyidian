"""HTTP API và trang HTML lịch sử thông báo Owner theo workspace (WP-04F / CRY-483, CRY-484)."""

from __future__ import annotations

from typing import Annotated, cast
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from trading_bot.admin.web_router import AdminHTMLRoute, _templates, issue_admin_csrf_token
from trading_bot.application.outbox import UnitOfWork
from trading_bot.application.owner_notifications import (
    DELIVERY_STATUSES,
    NOTIFICATION_CATEGORIES,
    get_owner_notification,
    list_owner_notifications,
)
from trading_bot.auth.policy import Permission, Role
from trading_bot.auth.route_policy import permission_route
from trading_bot.auth.router import current_identity
from trading_bot.auth.service import AuthIdentity

router = APIRouter(prefix="/api/v1/owner-notifications", tags=["owner notifications"])
html_router = APIRouter(prefix="/admin", tags=["admin web"], route_class=AdminHTMLRoute)

_OWNER_READ_POLICY = permission_route(
    Permission.WORKSPACE_READ,
    denied_detail="Không đủ quyền xem thông báo Owner",
)

_CATEGORY_LABELS_VI: dict[str, str] = {
    "runtime": "Vận hành bot",
    "settings": "Cấu hình",
    "risk": "Rủi ro",
    "strategy": "Chiến lược",
    "approval": "Phê duyệt",
    "incident": "Sự cố",
}

_DELIVERY_STATUS_LABELS_VI: dict[str, str] = {
    "PENDING": "Đang chờ gửi",
    "PROCESSING": "Đang xử lý",
    "SENT": "Đã gửi Telegram",
    "DEAD": "Lỗi gửi (Dead-letter)",
    "CANCELLED": "Đã hủy gửi",
    "HISTORY_ONLY": "Chỉ lưu lịch sử",
}


def _get_sessions(request: Request) -> async_sessionmaker[AsyncSession]:
    factory = cast(
        async_sessionmaker[AsyncSession] | None,
        getattr(request.app.state, "session_factory", None),
    )
    if factory is None:
        raise HTTPException(status_code=503, detail="Kết nối cơ sở dữ liệu chưa sẵn sàng")
    return factory


def _require_owner(identity: AuthIdentity) -> None:
    if Role.OWNER not in identity.principal.roles:
        raise HTTPException(
            status_code=403,
            detail="Chỉ chủ sở hữu workspace (OWNER) mới được phép truy cập.",
            headers={"Cache-Control": "no-store"},
        )


@router.get(
    "",
    summary="Liệt kê thông báo Owner trong workspace hiện tại",
    dependencies=[_OWNER_READ_POLICY],
)
async def api_list_owner_notifications(
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    request: Request,
    response: Response,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query()] = None,
    category: Annotated[str | None, Query()] = None,
    delivery_status: Annotated[str | None, Query()] = None,
) -> dict[str, object]:
    _require_owner(identity)
    response.headers["Cache-Control"] = "no-store"
    sessions = _get_sessions(request)
    async with UnitOfWork(
        sessions,
        workspace_id=identity.principal.workspace_id,
        actor_membership_id=identity.principal.membership_id,
        snapshot_read_only=True,
    ) as unit:
        try:
            page = await list_owner_notifications(
                unit.session,
                workspace_id=identity.principal.workspace_id,
                membership_id=identity.principal.membership_id,
                cursor=cursor,
                limit=limit,
                category=category,
                delivery_status=delivery_status,
            )
        except ValueError as error:
            raise HTTPException(
                status_code=422, detail=str(error), headers={"Cache-Control": "no-store"}
            ) from error
    return {
        "items": [item.to_dict() for item in page.items],
        "next_cursor": page.next_cursor,
    }


@router.get(
    "/{event_id}",
    summary="Xem chi tiết 1 thông báo Owner trong workspace hiện tại",
    dependencies=[_OWNER_READ_POLICY],
)
async def api_get_owner_notification(
    event_id: UUID,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    request: Request,
    response: Response,
) -> dict[str, object]:
    _require_owner(identity)
    response.headers["Cache-Control"] = "no-store"
    sessions = _get_sessions(request)
    async with UnitOfWork(
        sessions,
        workspace_id=identity.principal.workspace_id,
        actor_membership_id=identity.principal.membership_id,
        snapshot_read_only=True,
    ) as unit:
        item = await get_owner_notification(
            unit.session,
            workspace_id=identity.principal.workspace_id,
            membership_id=identity.principal.membership_id,
            event_id=event_id,
        )
    if item is None:
        raise HTTPException(
            status_code=404,
            detail="Không tìm thấy thông báo.",
            headers={"Cache-Control": "no-store"},
        )
    return {"item": item.to_dict()}


@html_router.get(
    "/notifications",
    response_class=HTMLResponse,
    summary="Trang lịch sử thông báo Owner theo workspace",
    dependencies=[_OWNER_READ_POLICY],
)
async def admin_owner_notifications_page(
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    request: Request,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query()] = None,
    category: Annotated[str | None, Query()] = None,
    delivery_status: Annotated[str | None, Query()] = None,
) -> Response:
    _require_owner(identity)
    sessions = _get_sessions(request)
    async with UnitOfWork(
        sessions,
        workspace_id=identity.principal.workspace_id,
        actor_membership_id=identity.principal.membership_id,
        snapshot_read_only=True,
    ) as unit:
        try:
            page = await list_owner_notifications(
                unit.session,
                workspace_id=identity.principal.workspace_id,
                membership_id=identity.principal.membership_id,
                cursor=cursor,
                limit=limit,
                category=category,
                delivery_status=delivery_status,
            )
        except ValueError as error:
            raise HTTPException(
                status_code=422, detail=str(error), headers={"Cache-Control": "no-store"}
            ) from error

    return _templates(request).TemplateResponse(
        request=request,
        name="admin/notifications.html",
        context={
            "identity": identity,
            "csrf_token": await issue_admin_csrf_token(request),
            "items": [item.to_dict() for item in page.items],
            "next_cursor": page.next_cursor,
            "limit": limit,
            "selected_category": (category or "").strip().lower(),
            "selected_status": (delivery_status or "").strip().upper(),
            "categories": NOTIFICATION_CATEGORIES,
            "category_labels": _CATEGORY_LABELS_VI,
            "delivery_statuses": sorted(DELIVERY_STATUSES | {"HISTORY_ONLY"}),
            "status_labels": _DELIVERY_STATUS_LABELS_VI,
        },
        headers={"Cache-Control": "no-store"},
    )


@html_router.get(
    "/notifications/{event_id}",
    response_class=HTMLResponse,
    summary="Trang chi tiết một thông báo Owner theo workspace",
    dependencies=[_OWNER_READ_POLICY],
)
async def admin_owner_notification_detail_page(
    event_id: UUID,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    request: Request,
) -> Response:
    _require_owner(identity)
    sessions = _get_sessions(request)
    async with UnitOfWork(
        sessions,
        workspace_id=identity.principal.workspace_id,
        actor_membership_id=identity.principal.membership_id,
        snapshot_read_only=True,
    ) as unit:
        item = await get_owner_notification(
            unit.session,
            workspace_id=identity.principal.workspace_id,
            membership_id=identity.principal.membership_id,
            event_id=event_id,
        )
    if item is None:
        raise HTTPException(
            status_code=404,
            detail="Không tìm thấy thông báo.",
            headers={"Cache-Control": "no-store"},
        )
    return _templates(request).TemplateResponse(
        request=request,
        name="admin/notification_detail.html",
        context={
            "identity": identity,
            "csrf_token": await issue_admin_csrf_token(request),
            "item": item.to_dict(),
            "category_labels": _CATEGORY_LABELS_VI,
            "status_labels": _DELIVERY_STATUS_LABELS_VI,
        },
        headers={"Cache-Control": "no-store"},
    )


__all__ = ["html_router", "router"]
