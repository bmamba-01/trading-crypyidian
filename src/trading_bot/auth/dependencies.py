"""Các dependency xác thực phiên và kiểm tra CSRF dùng chung cho HTTP routers."""

from __future__ import annotations

import inspect
from typing import Annotated, NoReturn, cast
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request

from trading_bot.auth.cookies import read_session_cookie
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity, AuthService
from trading_bot.observability.security_audit import (
    OUTCOME_DENIED,
    SECURITY_ACTION_CSRF_FAILED,
    extract_client_ip_from_request,
    record_security_audit_event,
    request_security_audit_scope,
)


def get_auth_service(request: Request) -> AuthService:
    """Lấy ``AuthService`` từ ``app.state``; lỗi 503 nếu tiến trình chưa nối dịch vụ xác thực."""
    service = cast(AuthService | None, getattr(request.app.state, "auth_service", None))
    if service is None:
        raise HTTPException(status_code=503, detail="Dịch vụ xác thực chưa sẵn sàng")
    return service


def raise_auth_failure(error: AuthenticationFailure) -> NoReturn:
    """Chuyển lỗi xác thực thành ``HTTPException`` với mã trạng thái an toàn."""
    detail: str | dict[str, str] = (
        {"code": error.code, "message": error.message} if error.code is not None else error.message
    )
    raise HTTPException(status_code=error.status_code, detail=detail) from error


# Các endpoint đọc nền (polling / SSE) không được tự động gia hạn phiên (last_seen_at).
BACKGROUND_READ_PATHS: frozenset[str] = frozenset(
    {
        "/admin/api/live/snapshot",
        "/admin/api/live/stream",
        "/admin/api/dashboard/realtime",
        "/admin/api/bots/{bot_id}/realtime",
        "/admin/api/chart",
        "/admin/api/chart/overview",
        "/admin/api/chart/strategy-diagnostics",
        "/admin/api/workers/readiness",
        "/admin/api/workbench/metrics-alerts",
        "/api/v1/incidents/operational-alerts",
    }
)


def _is_background_read(request: Request) -> bool:
    if request.method.upper() != "GET":
        return False
    route = request.scope.get("route")
    route_path = getattr(route, "path", None)
    path = route_path if isinstance(route_path, str) else request.url.path
    return path in BACKGROUND_READ_PATHS


async def current_identity(
    request: Request, service: Annotated[AuthService, Depends(get_auth_service)]
) -> AuthIdentity:
    """Xác thực cookie phiên ở mọi request và trả về ``AuthIdentity`` hiện hành."""
    cookie_value = read_session_cookie(request)
    refresh_last_seen = not _is_background_read(request)
    try:
        if "refresh_last_seen" in inspect.signature(service.authenticate).parameters:
            identity = await service.authenticate(cookie_value, refresh_last_seen=refresh_last_seen)
        else:
            identity = await service.authenticate(cookie_value)
    except AuthenticationFailure as error:
        raise_auth_failure(error)
    request.state.security_identity = identity
    request.state.security_session_cookie = cookie_value
    return identity


_SAFE_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def verify_request_origin(request: Request, *, allow_null_origin: bool = False) -> None:
    """Kiểm tra ``Sec-Fetch-Site`` và ``Origin`` cho các request thay đổi trạng thái."""
    if request.method.upper() in _SAFE_HTTP_METHODS:
        return
    sec_fetch_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sec_fetch_site and sec_fetch_site != "same-origin":
        raise AuthenticationFailure(
            403,
            "Yêu cầu bị từ chối do nguồn gốc (Sec-Fetch-Site) không hợp lệ",
            code="CSRF_ORIGIN_REJECTED",
        )
    origin = (request.headers.get("Origin") or "").strip()
    if not origin:
        return
    if origin.lower() == "null":
        if allow_null_origin:
            return
        raise AuthenticationFailure(
            403,
            "Yêu cầu bị từ chối do Origin không hợp lệ",
            code="CSRF_ORIGIN_REJECTED",
        )
    parsed = urlsplit(origin)
    if (
        not parsed.scheme
        or not parsed.netloc
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise AuthenticationFailure(
            403,
            "Yêu cầu bị từ chối do Origin không hợp lệ",
            code="CSRF_ORIGIN_REJECTED",
        )
    raw_host = (
        request.headers.get("X-Forwarded-Host") or request.headers.get("Host") or request.url.netloc
    )
    host = raw_host.split(",", 1)[0].strip().lower()
    raw_proto = request.headers.get("X-Forwarded-Proto") or request.url.scheme
    proto = raw_proto.split(",", 1)[0].strip().lower()
    expected_origin = f"{proto}://{host}"
    actual_origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    if not host or actual_origin != expected_origin:
        raise AuthenticationFailure(
            403,
            "Yêu cầu bị từ chối do Origin không khớp máy chủ",
            code="CSRF_ORIGIN_REJECTED",
        )


def assert_same_origin(request: Request) -> None:
    """Kiểm tra ``Sec-Fetch-Site``/``Origin`` và chuyển lỗi sang ``HTTPException`` 403."""
    try:
        verify_request_origin(request)
    except AuthenticationFailure as error:
        raise_auth_failure(error)


async def require_csrf(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    service: Annotated[AuthService, Depends(get_auth_service)],
) -> AuthIdentity:
    """Xác thực phiên, ``Origin``/``Sec-Fetch-Site`` và ``X-CSRF-Token`` cho API mutation."""
    cookie_value = read_session_cookie(request)
    try:
        with request_security_audit_scope(request, session_cookie=cookie_value):
            verify_request_origin(request)
            await service.verify_csrf(
                cookie_value,
                request.headers.get("X-CSRF-Token"),
            )
    except AuthenticationFailure as error:
        request.state.security_403_audited = True
        if not getattr(service, "_sec32_csrf_audited", False):
            with request_security_audit_scope(request, session_cookie=cookie_value):
                await record_security_audit_event(
                    workspace_id=identity.principal.workspace_id,
                    actor_membership_id=identity.principal.membership_id,
                    action=SECURITY_ACTION_CSRF_FAILED,
                    target_type="http_route",
                    target_id=identity.principal.session_id,
                    reason=f"{request.method} {request.url.path}: {error.message}",
                    outcome=OUTCOME_DENIED,
                    sessions=getattr(request.app.state, "session_factory", None),
                )
                detector = getattr(request.app.state, "security_anomaly_detector", None)
                if detector is not None:
                    await detector.observe_probing_failure(
                        workspace_id=identity.principal.workspace_id,
                        actor_membership_id=identity.principal.membership_id,
                        action=SECURITY_ACTION_CSRF_FAILED,
                        client_ip=extract_client_ip_from_request(request),
                        reason=error.message,
                    )
        raise_auth_failure(error)
    return identity


__all__ = [
    "assert_same_origin",
    "current_identity",
    "get_auth_service",
    "raise_auth_failure",
    "require_csrf",
    "verify_request_origin",
]
