"""Trang chỉ đọc tiếng Việt cho quan sát và metadata độ lệch WP06."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.exc import SQLAlchemyError

from trading_bot.adapters.database.repositories.learning_observations_admin import (
    LearningObservationAdminItem,
)
from trading_bot.admin.web_router import AdminHTMLRoute, _auth_service, _templates
from trading_bot.application.learning_observations_admin import (
    LearningObservationsAdminService,
)
from trading_bot.auth.cookies import read_session_cookie
from trading_bot.auth.policy import (
    RECENT_MFA_LIFETIME,
    MfaMethod,
    Permission,
    Principal,
    authorize,
)
from trading_bot.auth.route_policy import permission_route
from trading_bot.auth.router import current_identity
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity

router = APIRouter(tags=["admin web"], route_class=AdminHTMLRoute)

_KIND_TITLES = {
    "observation": "Quan sát gần đây",
    "assessment": "Đánh giá chất lượng dữ liệu",
    "proposal": "Đề xuất xem xét huấn luyện lại",
}
_OBSERVATION_REASONS = {
    "UNCALIBRATED_SCORE": "Mô hình chưa được hiệu chuẩn",
    "FEATURE_SCHEMA_MISMATCH": "Lược đồ dữ liệu không khớp",
    "SOURCE_RIGHTS_INELIGIBLE": "Chưa đủ quyền sử dụng nguồn dữ liệu",
    "MODEL_UNAVAILABLE": "Mô hình chưa sẵn sàng",
    "MISSING_EVIDENCE": "Thiếu bằng chứng cần thiết",
}
_DRIFT_REASONS = {
    "baseline_missing": "Thiếu quyết định đối chiếu",
    "coverage_below_threshold": "Độ bao phủ dưới ngưỡng",
    "low_sample": "Số lượng quan sát còn thấp",
    "performance_not_evaluable": "Chưa đủ dữ liệu để đánh giá hiệu năng",
    "quality_below_threshold": "Chất lượng dữ liệu dưới ngưỡng",
    "rights_unverified": "Quyền sử dụng dữ liệu chưa xác minh",
    "schema_incompatible": "Lược đồ dữ liệu không tương thích",
}
_DATA_STATUS = {
    "detected": "Phát hiện vấn đề chất lượng dữ liệu",
    "no_drift": "Chưa phát hiện vấn đề theo đánh giá này",
    "inconclusive": "Chưa đủ bằng chứng để kết luận",
}


@router.get(
    "/admin/learning/observations",
    dependencies=[
        permission_route(
            Permission.LEARNING_MODEL_READ,
            Permission.LEARNING_INCIDENT_MANAGE,
            denied_detail="Không đủ quyền xem quan sát hoặc quản lý sự cố học máy.",
        )
    ],
)
async def learning_observations_admin_page(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Hiển thị danh sách mô hình hoặc riêng sổ sự cố theo quyền của Principal."""
    response.headers["Cache-Control"] = "no-store"
    principal = identity.principal
    can_read_models = authorize(principal, Permission.LEARNING_MODEL_READ)
    can_manage_incidents = authorize(principal, Permission.LEARNING_INCIDENT_MANAGE)
    if not can_read_models and not can_manage_incidents:
        raise HTTPException(
            status_code=403,
            detail="Không đủ quyền xem quan sát hoặc quản lý sự cố học máy.",
            headers={"Cache-Control": "no-store"},
        )
    records: tuple[LearningObservationAdminItem, ...] = ()
    if can_read_models:
        service = cast(
            LearningObservationsAdminService | None,
            getattr(request.app.state, "learning_observations_admin_service", None),
        )
        if service is None:
            raise HTTPException(
                status_code=503,
                detail="Dịch vụ quan sát mô hình chưa sẵn sàng.",
                headers={"Cache-Control": "no-store"},
            )
        try:
            records = await service.for_principal(principal).list_recent(limit=50)
        except PermissionError as error:
            raise HTTPException(
                status_code=403,
                detail="Không đủ quyền xem quan sát mô hình.",
                headers={"Cache-Control": "no-store"},
            ) from error

    groups = tuple(
        {
            "kind": kind,
            "title": _KIND_TITLES[kind],
            "records": tuple(_present_record(record) for record in records if record.kind == kind),
        }
        for kind in ("observation", "assessment", "proposal")
    )
    incident_events: tuple[dict[str, object], ...] = ()
    open_holds: tuple[dict[str, object], ...] = ()
    actionable_proposals: tuple[dict[str, object], ...] = ()
    csrf_token: str | None = None
    recent_totp = _recent_totp(principal)
    if can_manage_incidents:
        incident_service = getattr(request.app.state, "learning_incident_entry_hold_service", None)
        if incident_service is None:
            raise HTTPException(
                status_code=503,
                detail="Dịch vụ chặn lệnh vào do sự cố chưa sẵn sàng.",
                headers={"Cache-Control": "no-store"},
            )
        try:
            facade = incident_service.for_principal(principal)
            history = await facade.list_history(limit=200)
            active_events = await facade.list_open_holds(limit=100)
            candidates = await facade.list_actionable_proposals(limit=20)
            csrf_token = await _auth_service(request).issue_csrf_token(read_session_cookie(request))
        except PermissionError as error:
            raise HTTPException(
                status_code=403,
                detail="Không đủ quyền xem sự cố học máy.",
                headers={"Cache-Control": "no-store"},
            ) from error
        except AuthenticationFailure as error:
            raise HTTPException(
                status_code=error.status_code,
                detail=error.message,
                headers={"Cache-Control": "no-store"},
            ) from error
        except (SQLAlchemyError, ValueError) as error:
            raise HTTPException(
                status_code=503,
                detail="Chưa thể đọc trạng thái sự cố an toàn.",
                headers={"Cache-Control": "no-store"},
            ) from error
        incident_events = tuple(
            {
                "event": event,
                "action_label": (
                    "Đang chặn lệnh vào" if event.action.value == "HOLD" else "Đã tháo chặn"
                ),
            }
            for event in history
        )
        open_holds = tuple({"event": event} for event in active_events)
        actionable_proposals = tuple(
            {
                "candidate": candidate,
                "reason_labels": tuple(
                    _DRIFT_REASONS.get(reason, "Lý do chưa nhận diện")
                    for reason in candidate.reason_codes
                ),
            }
            for candidate in candidates
        )
    return _templates(request).TemplateResponse(
        request=request,
        name="admin/learning_observations.html",
        context={
            "identity": identity,
            "groups": groups,
            "record_count": len(records),
            "can_read_models": can_read_models,
            "can_manage_incidents": can_manage_incidents,
            "incident_events": incident_events,
            "open_holds": open_holds,
            "actionable_proposals": actionable_proposals,
            "csrf_token": csrf_token,
            "recent_totp": recent_totp,
        },
        headers={"Cache-Control": "no-store"},
    )


def _recent_totp(principal: Principal) -> bool:
    verified_at = principal.mfa_verified_at
    now = datetime.now(UTC)
    return (
        principal.mfa_method is MfaMethod.TOTP
        and isinstance(verified_at, datetime)
        and verified_at.tzinfo is not None
        and verified_at.utcoffset() is not None
        and verified_at <= now
        and now - verified_at <= RECENT_MFA_LIFETIME
    )


def _present_record(record: Any) -> dict[str, object]:
    metadata = record.metadata
    fields: tuple[tuple[str, str], ...]
    if record.kind == "observation":
        challenger_reason = metadata.get("challenger_reason")
        fields = (
            ("Mã mô hình thử nghiệm", _short(metadata.get("challenger_registry_id"))),
            ("Phiên bản mô hình", _display(metadata.get("challenger_revision"))),
            (
                "Lý do tạm dừng",
                _OBSERVATION_REASONS.get(
                    challenger_reason if isinstance(challenger_reason, str) else "",
                    "Chưa xác định",
                ),
            ),
            ("Quyết định chiến lược", _incumbent_status(metadata.get("incumbent_status"))),
            ("Độ bao phủ snapshot", _percent(metadata.get("snapshot_coverage"))),
            ("Chất lượng snapshot", _boolean(metadata.get("snapshot_quality_ok"))),
            ("Tương thích lược đồ", _boolean(metadata.get("schema_compatible"))),
            ("Quyền dữ liệu", _boolean(metadata.get("rights_eligible"))),
            ("Phiên bản mô hình đang dùng", _display(metadata.get("active_pointer_version"))),
        )
        status = "ABSTAIN — chưa đánh giá hiệu năng"
    elif record.kind == "assessment":
        reasons = metadata.get("reason_codes")
        reason_codes = reasons if isinstance(reasons, list) else []
        policy_version = metadata.get("policy_version")
        window_end_label = {
            "coverage-v1": "Mốc quan sát cuối (UTC)",
            "coverage-v2-30d": "Mốc đánh giá (UTC)",
        }.get(
            policy_version if isinstance(policy_version, str) else "",
            "Mốc kết thúc cửa sổ (UTC)",
        )
        data_quality_status = metadata.get("data_quality_status")
        reason_labels = tuple(
            _DRIFT_REASONS.get(item, "Lý do chưa nhận diện")
            for item in reason_codes
            if isinstance(item, str)
        )
        fields = (
            ("Mã mô hình trong nhóm", _short(metadata.get("cohort_registry_id"))),
            ("Phiên bản mô hình", _display(metadata.get("cohort_revision"))),
            ("Phiên bản policy", _display(metadata.get("policy_version"))),
            (
                "Cửa sổ quan sát",
                (
                    f"{metadata['observation_window_days']} ngày"
                    if metadata.get("observation_window_days") is not None
                    else "Toàn bộ lịch sử (policy cũ)"
                ),
            ),
            ("Bắt đầu nhóm quan sát (UTC)", _utc_display(metadata.get("window_start"))),
            (window_end_label, _utc_display(metadata.get("window_end"))),
            (
                "Số quan sát / ngưỡng tối thiểu",
                f"{_display(metadata.get('member_count'))} / "
                f"{_display(metadata.get('minimum_observations'))}",
            ),
            ("Quan sát đủ điều kiện", _display(metadata.get("eligible_count"))),
            (
                "Đánh giá dữ liệu",
                _DATA_STATUS.get(
                    data_quality_status if isinstance(data_quality_status, str) else "",
                    "Chưa xác định",
                ),
            ),
            ("Đánh giá hiệu năng", "Chưa đủ bằng chứng"),
            ("Độ bao phủ trung bình", _percent(metadata.get("snapshot_coverage_rate"))),
            ("Tỷ lệ snapshot đạt chất lượng", _percent(metadata.get("quality_rate"))),
            ("Tỷ lệ ABSTAIN", _percent(metadata.get("abstention_rate"))),
            ("Lý do", " · ".join(reason_labels) if reason_labels else "Không có"),
        )
        status = _DATA_STATUS.get(
            data_quality_status if isinstance(data_quality_status, str) else "",
            "Chưa xác định",
        )
    else:
        reasons = metadata.get("reason_codes")
        reason_codes = reasons if isinstance(reasons, list) else []
        reason_labels = tuple(
            _DRIFT_REASONS.get(item, "Lý do chưa nhận diện")
            for item in reason_codes
            if isinstance(item, str)
        )
        fields = (
            ("Mã đánh giá", _short(metadata.get("assessment_id"))),
            ("Phiên bản policy", _display(metadata.get("policy_version"))),
            ("Lý do đề xuất", " · ".join(reason_labels) if reason_labels else "Không có"),
            ("Dấu vân tay nhóm dữ liệu", _short(metadata.get("membership_digest"))),
        )
        status = "Chờ người đánh giá"
    return {
        "record_id": str(record.record_id),
        "occurred_at": record.occurred_at,
        "status": status,
        "fields": fields,
    }


def _utc_display(value: object) -> str:
    """Trình bày mốc metadata theo UTC với định dạng dễ đọc trên di động."""
    if value is None:
        return "Chưa có"
    timestamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(timestamp, datetime) or timestamp.tzinfo is None:
        return "Chưa có"
    return timestamp.astimezone(UTC).strftime("%d/%m/%Y %H:%M:%S")


def _display(value: object) -> str:
    return "Chưa có" if value is None else str(value)


def _short(value: object, *, length: int = 12) -> str:
    if value is None:
        return "Chưa có"
    text = str(value)
    return text if len(text) <= length else f"{text[:length]}…"


def _percent(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "Chưa đủ dữ liệu"
    return f"{value * 100:.1f}%".replace(".", ",")


def _boolean(value: object) -> str:
    return "Đạt" if value is True else "Chưa đạt" if value is False else "Chưa xác minh"


def _incumbent_status(value: object) -> str:
    if not isinstance(value, str):
        return "Chưa xác định"
    return {
        "CANDIDATE": "Đề xuất vào lệnh",
        "ABSTAIN": "Tạm bỏ qua",
        "VETO": "Bị chặn bởi chiến lược",
    }.get(value, "Chưa xác định")


__all__ = ["learning_observations_admin_page", "router"]
