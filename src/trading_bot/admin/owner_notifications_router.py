"""API lịch sử thông báo của Owner, giới hạn theo workspace đang đăng nhập."""

from __future__ import annotations

import logging
from typing import Annotated, cast
from urllib.parse import urlencode
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from trading_bot.admin.presentation import local_minute, local_time
from trading_bot.application.outbox import UnitOfWork
from trading_bot.application.owner_notifications import (
    get_owner_notification,
    list_owner_notifications,
)
from trading_bot.auth.route_policy import owner_route
from trading_bot.auth.router import current_identity
from trading_bot.auth.service import AuthIdentity

router = APIRouter(prefix="/api/v1/owner-notifications", tags=["owner notifications"])
pages_router = APIRouter(prefix="/admin", tags=["owner notification pages"])
logger = logging.getLogger(__name__)


def _get_sessions(request: Request) -> async_sessionmaker[AsyncSession]:
    sessions = cast(
        async_sessionmaker[AsyncSession] | None,
        getattr(request.app.state, "session_factory", None),
    )
    if sessions is None:
        raise HTTPException(
            status_code=503,
            detail="Dịch vụ notification chưa sẵn sàng",
            headers={"Cache-Control": "no-store"},
        )
    return sessions


async def _set_no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


def _query_error(error: ValueError) -> HTTPException:
    return HTTPException(
        status_code=422,
        detail=str(error),
        headers={"Cache-Control": "no-store"},
    )


def _page_templates(request: Request) -> Jinja2Templates:
    """Dùng bộ template dùng chung và bộ định dạng thời gian tiếng Việt."""
    templates = cast(Jinja2Templates, getattr(request.app.state, "templates", None))
    if templates is None:
        raise HTTPException(
            status_code=503,
            detail="Giao diện notification chưa sẵn sàng",
            headers={"Cache-Control": "no-store"},
        )
    templates.env.filters.update(local_minute=local_minute, local_time=local_time)
    return templates


def _page_status(status: str) -> str:
    return {
        "PENDING": "Đang chờ gửi",
        "PROCESSING": "Đang gửi",
        "SENT": "Gửi thành công",
        "DEAD": "Gửi thất bại",
        "CANCELLED": "Đã hủy gửi",
        "NOT_SENT": "Không gửi qua Telegram",
        "NOT_TARGETED": "Không có delivery tới bạn",
    }.get(status, "Chưa xác định")


@pages_router.get(
    "/notifications",
    dependencies=[Depends(_set_no_store), owner_route()],
    summary="Lịch sử notification của Owner",
)
async def owner_notifications_history_page(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    cursor: Annotated[str | None, Query(max_length=512)] = None,
    category: Annotated[str | None, Query(max_length=40)] = None,
    delivery_status: Annotated[str | None, Query(max_length=40)] = None,
) -> Response:
    """Hiển thị 20 notification mới nhất trong workspace và membership của Owner hiện tại."""
    response.headers["Cache-Control"] = "no-store"
    principal = identity.principal
    try:
        async with UnitOfWork(
            _get_sessions(request),
            workspace_id=principal.workspace_id,
            actor_membership_id=principal.membership_id,
            snapshot_read_only=True,
        ) as unit:
            page = await list_owner_notifications(
                unit.session,
                workspace_id=principal.workspace_id,
                membership_id=principal.membership_id,
                cursor=cursor,
                limit=20,
                category=category,
                delivery_status=delivery_status,
            )
    except ValueError as error:
        raise _query_error(error) from error
    except SQLAlchemyError:
        logger.warning("Không tải được lịch sử notification Owner trong workspace hiện tại.")
        return _page_templates(request).TemplateResponse(
            request=request,
            name="admin/notification_error.html",
            context={"identity": identity},
            status_code=503,
            headers={"Cache-Control": "no-store"},
        )

    filters = {"category": category, "delivery_status": delivery_status}
    next_cursor = page.get("next_cursor")
    next_page_url = None
    if isinstance(next_cursor, str) and next_cursor:
        query = {"cursor": next_cursor, **{key: value for key, value in filters.items() if value}}
        next_page_url = f"/admin/notifications?{urlencode(query)}"
    items = page.get("items")
    return _page_templates(request).TemplateResponse(
        request=request,
        name="admin/notifications.html",
        context={
            "identity": identity,
            "items": items if isinstance(items, list) else [],
            "category": category or "",
            "delivery_status": delivery_status or "",
            "next_page_url": next_page_url,
            "status_label": _page_status,
        },
        headers={"Cache-Control": "no-store"},
    )


@pages_router.get(
    "/notifications/{event_id}",
    dependencies=[Depends(_set_no_store), owner_route()],
    summary="Chi tiết notification của Owner",
)
async def owner_notification_detail_page(
    event_id: UUID,
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Hiển thị chi tiết an toàn, chỉ có delivery status của Owner đang đăng nhập."""
    response.headers["Cache-Control"] = "no-store"
    principal = identity.principal
    try:
        async with UnitOfWork(
            _get_sessions(request),
            workspace_id=principal.workspace_id,
            actor_membership_id=principal.membership_id,
            snapshot_read_only=True,
        ) as unit:
            notification = await get_owner_notification(
                unit.session,
                workspace_id=principal.workspace_id,
                membership_id=principal.membership_id,
                event_id=event_id,
            )
    except SQLAlchemyError:
        logger.warning("Không tải được chi tiết notification Owner trong workspace hiện tại.")
        return _page_templates(request).TemplateResponse(
            request=request,
            name="admin/notification_error.html",
            context={"identity": identity},
            status_code=503,
            headers={"Cache-Control": "no-store"},
        )
    if notification is None:
        raise HTTPException(
            status_code=404,
            detail="Không tìm thấy notification trong workspace hiện tại.",
            headers={"Cache-Control": "no-store"},
        )
    return _page_templates(request).TemplateResponse(
        request=request,
        name="admin/notification_detail.html",
        context={
            "identity": identity,
            "notification": notification,
            "status_label": _page_status(str(notification["delivery_status"])),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get(
    "",
    dependencies=[Depends(_set_no_store), owner_route()],
    summary="Lịch sử thông báo của Owner",
    description="Lấy notification của workspace hiện tại; client không thể chọn workspace khác.",
)
async def list_owner_notification_items(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query(max_length=512)] = None,
    category: Annotated[str | None, Query(max_length=40)] = None,
    delivery_status: Annotated[str | None, Query(max_length=40)] = None,
) -> dict[str, object]:
    """Trả trang mới nhất; scope workspace/membership luôn lấy từ phiên đã xác thực."""
    response.headers["Cache-Control"] = "no-store"
    principal = identity.principal
    try:
        async with UnitOfWork(
            _get_sessions(request),
            workspace_id=principal.workspace_id,
            actor_membership_id=principal.membership_id,
            snapshot_read_only=True,
        ) as unit:
            return await list_owner_notifications(
                unit.session,
                workspace_id=principal.workspace_id,
                membership_id=principal.membership_id,
                cursor=cursor,
                limit=limit,
                category=category,
                delivery_status=delivery_status,
            )
    except ValueError as error:
        raise _query_error(error) from error


@router.get(
    "/{event_id}",
    dependencies=[Depends(_set_no_store), owner_route()],
    summary="Chi tiết notification của Owner",
    description="Không tiết lộ khác biệt giữa event vắng mặt và event thuộc workspace khác.",
)
async def get_owner_notification_item(
    event_id: UUID,
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> dict[str, object]:
    """Trả đúng event trong workspace hiện tại hoặc cùng một lỗi 404 tổng quát."""
    response.headers["Cache-Control"] = "no-store"
    principal = identity.principal
    async with UnitOfWork(
        _get_sessions(request),
        workspace_id=principal.workspace_id,
        actor_membership_id=principal.membership_id,
        snapshot_read_only=True,
    ) as unit:
        notification = await get_owner_notification(
            unit.session,
            workspace_id=principal.workspace_id,
            membership_id=principal.membership_id,
            event_id=event_id,
        )
    if notification is None:
        raise HTTPException(
            status_code=404,
            detail="Không tìm thấy notification trong workspace hiện tại.",
            headers={"Cache-Control": "no-store"},
        )
    return {"notification": notification}
