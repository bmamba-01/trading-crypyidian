"""Các trang HTML quản trị; dữ liệu và quyền vẫn do service/backend quyết định."""

import asyncio
import csv
import hashlib
import hmac
import inspect
import io
import json
import logging
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Literal, cast
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from trading_bot.adapters.database.repositories.operational_telemetry import (
    AdminTelemetryScopeDenied,
)
from trading_bot.admin.approval_service import ApprovalError
from trading_bot.admin.bot_schemas import CreateBotRequest
from trading_bot.admin.bot_service import BotAdminError, BotConfigAdminService
from trading_bot.admin.form_choices import (
    BOT_MAX_NOTIONAL_PRESETS,
    RISK_FIELD_SPECS,
    Choice,
    coin_choices,
    direction_choices,
    preset_choices,
    release_choices,
    risk_fields,
    setup_code_choices,
    strategy_id_choices,
    timeframe_choices,
)
from trading_bot.admin.presentation import (
    LABELS,
    MARKET_DOWN_COLOR,
    MARKET_FLAT_COLOR,
    MARKET_UP_COLOR,
    METRICS,
    PNL_METRIC_KEYS,
    label_vi,
    local_minute,
    local_time,
    number2_vi,
    number_vi,
    pnl_tone,
)
from trading_bot.admin.qr_svg import render_qr_svg
from trading_bot.admin.session_redirect import (
    ADMIN_HOME_PATH,
    NEXT_PARAM,
    login_redirect_for,
    safe_next_path,
)
from trading_bot.admin.strategy_card_service import StrategyCardAdminService
from trading_bot.admin.strategy_release_service import (
    StrategyReleaseAdminError,
    StrategyReleaseAdminService,
)
from trading_bot.application.analyst_review import AnalystReviewError, AnalystReviewService
from trading_bot.application.bot_lifecycle_guard import BotNotFlatError
from trading_bot.application.bot_operations import BotOperationsService, PrincipalBotOperations
from trading_bot.application.bot_reporting import (
    BotReportError,
    BotReportingService,
    BotReportQuery,
    ReportScope,
)
from trading_bot.application.bot_runtime_control import BotRuntimeControlError
from trading_bot.application.economic_calendar import (
    EconomicCalendarError,
    EconomicCalendarService,
)
from trading_bot.application.flatten_all import FlattenAllError, FlattenAllService
from trading_bot.application.killzone_schedule import (
    KillzoneScheduleError,
    KillzoneScheduleService,
)
from trading_bot.application.learning_post_mortem import LearningPostMortemService
from trading_bot.application.market_chart import (
    MARKET_CHART_DEFAULT_LIMIT,
    MARKET_CHART_INTERVAL_SECONDS,
    MARKET_CHART_MAX_LIMIT,
    build_market_chart_payload,
    chart_fingerprint_with_higher,
    higher_ob_timeframe,
)
from trading_bot.application.market_levels import price_levels
from trading_bot.application.market_narrative import decision_narrative, market_narrative
from trading_bot.application.market_overview import resolve_mtf_roles
from trading_bot.application.market_scanner import MarketScannerError, MarketScannerService
from trading_bot.application.operational_telemetry import OperationalHealthService
from trading_bot.application.signal_outcome_review import (
    SignalOutcomeReviewError,
    SignalOutcomeReviewService,
)
from trading_bot.application.strategy_pipeline.microscope import MicroscopeReplayService
from trading_bot.application.telegram_binding import (
    TelegramStepUpError,
    TelegramTopicSetupError,
)
from trading_bot.application.telegram_signal_subscription import (
    TelegramSignalSubscriptionError,
)
from trading_bot.application.telegram_signals import (
    ALL_NOTIFICATION_TYPES,
    TelegramDeliveryPolicy,
    TelegramSignalFilters,
)
from trading_bot.application.trade_journal import TradeJournalError
from trading_bot.auth.account_security_router import (
    RecoveryLoginRequest,
    get_account_security_service,
)
from trading_bot.auth.action_challenge import (
    ACTION_BREAKER_RESUME,
    ActionChallengeError,
    breaker_resume_payload,
    extract_step_up_proof,
    http_step_up_scope,
)
from trading_bot.auth.bot_policy import (
    WORKSPACE_BOT_ROLES,
    BotPermission,
    role_allows_bot_permission,
)
from trading_bot.auth.cookies import (
    clear_session_cookie,
    read_session_cookie,
    set_session_cookie,
)
from trading_bot.auth.mfa_recovery import AccountSecurityError
from trading_bot.auth.policy import (
    ROLE_PERMISSIONS,
    MfaMethod,
    Permission,
    Principal,
    Role,
    authorize,
)
from trading_bot.auth.route_policy import (
    BotScopePolicy,
    CsrfMode,
    EnforcementMode,
    bot_scoped_route,
    owner_route,
    permission_route,
    public_route,
    roles_route,
)
from trading_bot.auth.router import (
    authenticate_login,
    check_rate_limit,
    client_address,
    current_identity,
    enforce_endpoint_step_up,
    get_rate_limiter,
    login_account_scope,
    record_rate_limit_failure,
    record_rate_limit_success,
    require_csrf,
)
from trading_bot.auth.schemas import LoginRequest
from trading_bot.auth.security import TEST_TOTP_CODE
from trading_bot.auth.service import (
    RECENT_MFA_LIFETIME,
    SESSION_LIFETIME,
    AuthenticationFailure,
    AuthIdentity,
    AuthService,
)
from trading_bot.auth.session_activity import passive_session_read
from trading_bot.config.bot_settings import BotConfigOverlay
from trading_bot.config.workspace_settings import decimal_text
from trading_bot.domain.market.chart_timeline import (
    TIMELINE_VERSION,
    build_chart_timeline,
    macro_h06_status_view,
)
from trading_bot.domain.market.economic_calendar import IMPACT_LABELS_VI, EconomicEventInput
from trading_bot.domain.market.scanner import SCAN_INTERVALS, ScanCriteria
from trading_bot.domain.portfolio.post_mortem import evaluate_trade_post_mortem
from trading_bot.domain.portfolio.reporting import (
    REPORT_MODE,
    REPORT_VERSION,
)
from trading_bot.domain.portfolio.setup_statistics import trade_statistics
from trading_bot.domain.risk.circuit_breaker import (
    CircuitBreakerEngine,
    CircuitBreakerResumeDenied,
    OperationalTelemetry,
)
from trading_bot.domain.risk.risk_windows import (
    RISK_LOSS_WINDOW_POLICY,
    calculate_loss_windows,
)
from trading_bot.domain.strategy.setup_progress import context_conditions
from trading_bot.domain.strategy_card.schema import compute_canonical_hash
from trading_bot.observability.health import build_system_health_snapshot

try:
    VN_TZ: tzinfo = ZoneInfo("Asia/Ho_Chi_Minh")
except Exception:  # pragma: no cover
    VN_TZ = timezone(timedelta(hours=7))

LOGIN_CSRF_COOKIE = "crypidian_login_csrf"
LOGIN_CSRF_HOST_COOKIE = "__Host-crypidian_login_csrf"
# Đủ thời gian để mở ứng dụng xác thực hoặc trình quản lý mật khẩu; hết hạn thì trang đăng
# nhập được hiển thị lại với token mới thay vì trang lỗi.
LOGIN_CSRF_MAX_AGE_SECONDS = 900
LOGIN_FORM_EXPIRED_MESSAGE = (
    "Biểu mẫu đăng nhập đã hết hạn hoặc được mở ở tab khác. Vui lòng nhập lại mật khẩu và mã "
    "xác thực rồi gửi lại."
)


def _templates(request: Request) -> Jinja2Templates:
    """Đăng ký định dạng trình bày dùng chung cho mọi trang quản trị."""
    templates = cast(Jinja2Templates, request.app.state.templates)
    templates.env.filters.update(
        label_vi=label_vi,
        local_time=local_time,
        number_vi=number_vi,
        number2_vi=number2_vi,
        local_minute=local_minute,
        pnl_tone=pnl_tone,
    )
    templates.env.globals["report_metrics"] = METRICS
    templates.env.globals["pnl_metric_keys"] = PNL_METRIC_KEYS
    templates.env.globals["ui_labels_vi"] = LABELS
    # Chú giải chỉ số (UI-1): import cục bộ để thay đổi chỉ nằm trong hàm đăng ký này.
    from trading_bot.admin.presentation import METRIC_HELP_GLOBALS

    templates.env.globals.update(METRIC_HELP_GLOBALS)
    return templates


# Mã lý do an toàn được phép hiển thị trên trang lỗi (không chứa dữ liệu nội bộ), kèm gợi ý.
SAFE_ERROR_REASONS: dict[str, str] = {
    "FLATTEN_PREVIEW_STALE": (
        "Vị thế hoặc lệnh đã thay đổi sau khi tạo bản xem trước. Tạo bản xem trước mới rồi "
        "xác nhận lại."
    ),
    "FLATTEN_PREVIEW_EXPIRED": (
        "Bản xem trước đã quá 90 giây. Tạo bản xem trước mới rồi xác nhận lại."
    ),
    "FLATTEN_IDEMPOTENCY_KEY_REUSED": (
        "Bản xem trước này đã được dùng cho một lần xác nhận. Mở trang thao tác vừa tạo hoặc "
        "tạo bản xem trước mới."
    ),
    "RECENT_MFA_REQUIRED": "Cần xác thực MFA gần đây. Đăng nhập lại rồi thử lại.",
    "CONTROL_PERMISSION_DENIED": "Tài khoản không có quyền thực hiện thao tác này.",
    "CATALOG_HASH_MISMATCH": (
        "Mã băm (SHA-256) không khớp với danh mục chiến lược hiện hành. Hãy tải lại trang "
        "và chỉ công bố bản phát hành chính thức từ catalog."
    ),
    "CONTROL_REASON_REQUIRED": (
        "Lý do thao tác cần từ 3 đến 500 ký tự tiếng Việt rõ ràng để ghi vào nhật ký kiểm toán."
    ),
    "UNKNOWN_STRATEGY_RELEASE": (
        "Mã phát hành chiến lược không tồn tại trong danh mục sản phẩm hiện hành."
    ),
    "RELEASE_NOT_PUBLISHED": (
        "Bản phát hành chưa ở trạng thái Đã công bố trong không gian làm việc này."
    ),
}


class AdminHTTPException(StarletteHTTPException):
    """Lỗi trang HTML kèm mã lý do an toàn để trang lỗi gợi ý bước tiếp theo đúng."""

    def __init__(self, status_code: int, detail: str, *, reason_code: str) -> None:
        super().__init__(status_code=status_code, detail=detail)
        self.reason_code = reason_code if reason_code in SAFE_ERROR_REASONS else None


class AdminHTMLRoute(APIRoute):
    """Lỗi của trang HTML giữ mã HTTP và không phản chiếu dữ liệu nội bộ/biểu mẫu."""

    def get_route_handler(self) -> Any:
        original = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await original(request)
            except (StarletteHTTPException, RequestValidationError, AuthenticationFailure) as error:
                status = (
                    error.status_code
                    if isinstance(error, (StarletteHTTPException, AuthenticationFailure))
                    else 422
                )
                # Phiên hết hạn khi người dùng mở trang/gửi form HTML: về trang đăng nhập.
                redirect = login_redirect_for(request, status)
                if redirect is not None:
                    return redirect
                messages = {
                    401: "Phiên đăng nhập không hợp lệ hoặc đã hết hạn.",
                    403: "Xác thực hoặc quyền truy cập chưa đáp ứng yêu cầu.",
                    404: "Không tìm thấy nội dung trong phạm vi được cấp quyền.",
                    409: "Trạng thái đã thay đổi hoặc điều kiện vận hành chưa đáp ứng.",
                    422: "Thông tin gửi lên không hợp lệ hoặc chưa đầy đủ.",
                    429: "Bạn đã gửi quá nhiều yêu cầu. Hãy chờ rồi thử lại.",
                    503: "Dịch vụ tạm thời chưa sẵn sàng. Hãy thử lại sau.",
                }
                headers = (
                    dict(error.headers or {}) if isinstance(error, StarletteHTTPException) else {}
                )
                headers["Cache-Control"] = "no-store"
                is_api = request.url.path.startswith("/admin/api/")
                accept = (request.headers.get("accept") or "").lower()
                requests_json = "application/json" in accept and "text/html" not in accept
                if self.response_class is JSONResponse or is_api or requests_json:
                    payload: dict[str, Any] = {
                        "detail": messages.get(status, "Không thể xử lý yêu cầu này.")
                    }
                    reason_code = getattr(error, "reason_code", None)
                    if reason_code in SAFE_ERROR_REASONS:
                        payload["status"] = "error"
                        payload["code"] = reason_code
                    return JSONResponse(
                        payload,
                        status_code=status,
                        headers=headers,
                    )
                return _templates(request).TemplateResponse(
                    request=request,
                    name="admin/error.html",
                    context={
                        "identity": None,
                        "error_message": messages.get(status, "Không thể xử lý yêu cầu này."),
                        "error_status": status,
                        "error_reason_code": getattr(error, "reason_code", None),
                        "error_reason_hint": SAFE_ERROR_REASONS.get(
                            getattr(error, "reason_code", None) or ""
                        ),
                    },
                    status_code=status,
                    headers=headers,
                )

        return handle


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin", tags=["admin web"], route_class=AdminHTMLRoute)


@dataclass(frozen=True, slots=True)
class AdminBotView:
    """Thông tin bot an toàn để render, không chuyển ORM vào template."""

    id: str
    name: str
    status: str
    account_mode: str
    account_status: str
    readiness: str
    entry_state: str
    entry_allowed: bool
    control_revision: int
    needs_manual_enable: bool = False
    # None khi bot không khai báo mã: không tự điền BTCUSDT (dữ liệu bịa).
    symbol: str | None = None


def _admin_service(request: Request) -> BotConfigAdminService:
    service = cast(
        BotConfigAdminService | None, getattr(request.app.state, "bot_admin_service", None)
    )
    if service is None:
        raise HTTPException(status_code=503, detail="Dịch vụ quản trị bot chưa sẵn sàng")
    return service


def _operations(request: Request, identity: AuthIdentity) -> PrincipalBotOperations:
    service = cast(
        BotOperationsService | None, getattr(request.app.state, "bot_operations_service", None)
    )
    if service is None:
        raise HTTPException(status_code=503, detail="Dịch vụ vận hành bot chưa sẵn sàng")
    return service.for_principal(identity.principal)


def _reporting_service(request: Request) -> BotReportingService:
    service = cast(
        BotReportingService | None,
        getattr(request.app.state, "bot_reporting_service", None),
    )
    if service is None:
        raise HTTPException(status_code=503, detail="Dịch vụ báo cáo chưa sẵn sàng")
    return service


def _learning_post_mortem_service(request: Request) -> LearningPostMortemService:
    service = cast(
        LearningPostMortemService | None,
        getattr(request.app.state, "learning_post_mortem_service", None),
    )
    if service is None:
        service = LearningPostMortemService()
        request.app.state.learning_post_mortem_service = service
    return service


def _flatten_service(request: Request) -> FlattenAllService:
    service = cast(
        FlattenAllService | None, getattr(request.app.state, "flatten_all_service", None)
    )
    if service is None:
        raise HTTPException(status_code=503, detail="Dịch vụ flatten chưa sẵn sàng")
    return service


def _telegram_binding_service(request: Request) -> Any:
    service = getattr(request.app.state, "telegram_binding_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="Dịch vụ liên kết Telegram chưa sẵn sàng")
    return service


def _auth_service(request: Request) -> AuthService:
    service = cast(AuthService | None, getattr(request.app.state, "auth_service", None))
    if service is None:
        raise HTTPException(status_code=503, detail="Dịch vụ xác thực chưa sẵn sàng")
    return service


def _strategy_card_service(request: Request) -> StrategyCardAdminService:
    service = cast(
        StrategyCardAdminService | None,
        getattr(request.app.state, "strategy_card_service", None),
    )
    if service is None:
        service = StrategyCardAdminService()
        request.app.state.strategy_card_service = service
    return service


def _strategy_release_service(request: Request) -> StrategyReleaseAdminService:
    service = cast(
        StrategyReleaseAdminService | None,
        getattr(request.app.state, "strategy_release_service", None),
    )
    if service is None:
        service = StrategyReleaseAdminService()
        request.app.state.strategy_release_service = service
    return service


class StrategyReleaseActionRequest(BaseModel):
    """Yêu cầu công bố hoặc thu hồi một `strategy_release` từ Admin API."""

    release_id: str
    reason: str
    content_hash: str | None = None
    approval_id: UUID | None = None
    environment: str = "PAPER"


def _microscope_service(request: Request) -> MicroscopeReplayService:
    service = cast(
        MicroscopeReplayService | None,
        getattr(request.app.state, "microscope_replay_service", None),
    )
    if service is None:
        service = MicroscopeReplayService()
        request.app.state.microscope_replay_service = service
    return service


class InspectBarOHLCV(BaseModel):
    """Năm trường số hữu hạn; hình học nến vẫn để L0 của Microscope đánh giá."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    open: float = Field(ge=-1_000_000_000_000_000, le=1_000_000_000_000_000)
    high: float = Field(ge=-1_000_000_000_000_000, le=1_000_000_000_000_000)
    low: float = Field(ge=-1_000_000_000_000_000, le=1_000_000_000_000_000)
    close: float = Field(ge=-1_000_000_000_000_000, le=1_000_000_000_000_000)
    volume: float = Field(ge=-1_000_000_000_000_000, le=1_000_000_000_000_000)


class InspectBarContext(BaseModel):
    """Context nhỏ, có kiểu và giới hạn; không nhận dữ liệu tùy ý từ trình duyệt."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    timestamp: str | None = Field(default=None, max_length=64)
    direction: Literal["LONG", "SHORT"] | None = None
    macro_blackout: bool | None = None
    min_atr: float | None = Field(default=None, ge=0, le=1_000_000_000)
    max_atr: float | None = Field(default=None, ge=0, le=1_000_000_000)


class InspectBarRequest(BaseModel):
    """Yêu cầu kiểm định nến tức thời gửi từ giao diện Microscope Replay."""

    model_config = ConfigDict(extra="forbid")

    ohlcv: InspectBarOHLCV
    preset_id: str | None = Field(
        default=None, min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_.-]+$"
    )
    context: InspectBarContext | None = None


def _login_csrf_cookie_name(request: Request) -> str:
    settings = request.app.state.settings
    return LOGIN_CSRF_HOST_COOKIE if settings.app_env == "production" else LOGIN_CSRF_COOKIE


def _set_login_csrf_cookie(response: Response, request: Request, token: str) -> None:
    """Cookie host-only, HttpOnly và Strict ràng buộc token form trước khi có session."""
    response.set_cookie(
        _login_csrf_cookie_name(request),
        token,
        max_age=LOGIN_CSRF_MAX_AGE_SECONDS,
        path="/",
        secure=request.app.state.settings.app_env == "production",
        httponly=True,
        samesite="strict",
    )


def _clear_login_csrf_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(
        _login_csrf_cookie_name(request),
        path="/",
        secure=request.app.state.settings.app_env == "production",
        httponly=True,
        samesite="strict",
    )


# Tiêu đề và gợi ý cụ thể theo loại lỗi. Nội dung lỗi xác thực cố ý không nói trường nào sai
# để không lộ workspace/email có tồn tại hay không (chống dò tài khoản).
LOGIN_ERROR_DETAILS: dict[str, tuple[str, str]] = {
    "invalid": (
        "Đăng nhập không thành công",
        "Kiểm tra mã không gian làm việc, email, mật khẩu và mã xác thực. Mỗi mã 6 chữ số chỉ "
        "dùng được một lần; nếu vừa dùng, chờ mã mới (tối đa 30 giây).",
    ),
    "rate_limited": (
        "Tạm khóa đăng nhập",
        "Đã thử sai quá nhiều lần. Chờ hết thời gian giới hạn rồi thử lại.",
    ),
    "expired": (
        "Biểu mẫu đã hết hạn",
        "Trang đã được làm mới; nhập lại mật khẩu và mã xác thực.",
    ),
}


def _login_page(
    request: Request,
    *,
    error: str | None = None,
    status_code: int | None = None,
    error_kind: str = "invalid",
    next_path: str | None = None,
) -> Response:
    token = secrets.token_urlsafe(32)
    templates = _templates(request)
    page = templates.TemplateResponse(
        request=request,
        name="admin/login.html",
        context={
            "identity": None,
            "csrf_token": token,
            # Chỉ đường dẫn nội bộ `/admin...` đã kiểm tra mới được đưa vào form.
            "next_path": safe_next_path(next_path),
            "error": error,
            "error_title": LOGIN_ERROR_DETAILS.get(error_kind, LOGIN_ERROR_DETAILS["invalid"])[0],
            "error_hint": LOGIN_ERROR_DETAILS.get(error_kind, LOGIN_ERROR_DETAILS["invalid"])[1],
            "test_totp_code": (
                TEST_TOTP_CODE if request.app.state.settings.auth_test_totp_enabled else None
            ),
        },
        status_code=status_code or (401 if error else 200),
    )
    page.headers["Cache-Control"] = "no-store"
    _set_login_csrf_cookie(page, request, token)
    return page


@router.get(
    "/login",
    dependencies=[
        public_route(reason="Trang HTML đăng nhập Admin Web; cấp login CSRF cookie trước phiên.")
    ],
)
async def login_page(request: Request) -> Response:
    """Hiển thị form đăng nhập không lưu cache và cấp token chống login-CSRF.

    `next` (nếu an toàn) được giữ trong form để quay lại trang cũ sau khi đăng nhập.
    """
    return _login_page(request, next_path=request.query_params.get(NEXT_PARAM))


@router.post(
    "/login",
    dependencies=[
        public_route(
            reason=(
                "Xử lý form đăng nhập Admin Web với login CSRF cookie, "
                "mật khẩu, TOTP và rate limit."
            ),
            csrf=CsrfMode.LOGIN_COOKIE,
        )
    ],
)
async def submit_login(request: Request) -> Response:
    """Xử lý form HTML qua cùng service MFA/throttle với endpoint đăng nhập API."""
    try:
        values = await _parse_form(request)
    except HTTPException:
        raise
    cookie_token = request.cookies.get(_login_csrf_cookie_name(request), "")
    form_token = values.pop("csrf_token", "")
    next_path = safe_next_path(values.pop(NEXT_PARAM, ""))
    if not cookie_token or not form_token or not hmac.compare_digest(cookie_token, form_token):
        # Không xác thực gì: chỉ trả lại form với token mới để người dùng gửi lại.
        return _login_page(
            request,
            error=LOGIN_FORM_EXPIRED_MESSAGE,
            status_code=403,
            error_kind="expired",
            next_path=next_path,
        )
    try:
        credentials = LoginRequest.model_validate(values)
    except ValidationError:
        return _login_page(request, error="Thông tin đăng nhập không hợp lệ.", next_path=next_path)
    limiter = get_rate_limiter(request)
    service = _auth_service(request)
    try:
        result = await authenticate_login(
            workspace_slug=credentials.workspace_slug,
            email=credentials.email,
            password=credentials.password,
            code=credentials.code,
            address=client_address(request),
            service=service,
            limiter=limiter,
        )
    except HTTPException as error:
        if error.status_code >= 500:
            raise
        if error.status_code == 429:
            return _login_page(
                request,
                error="Thử lại sau khi hết thời gian giới hạn.",
                status_code=429,
                error_kind="rate_limited",
                next_path=next_path,
            )
        return _login_page(request, error="Thông tin đăng nhập không hợp lệ.", next_path=next_path)
    settings = request.app.state.settings
    response = Response(
        status_code=303,
        headers={"Location": next_path or ADMIN_HOME_PATH, "Cache-Control": "no-store"},
    )
    set_session_cookie(
        response,
        settings,
        result.cookie_value,
        max_age=int(SESSION_LIFETIME.total_seconds()),
    )
    _clear_login_csrf_cookie(response, request)
    return response


async def issue_admin_csrf_token(request: Request) -> str:
    """Cấp CSRF token cho form HTML Admin Web; trả chuỗi rỗng nếu stub test không gắn auth."""
    auth_service = getattr(request.app.state, "auth_service", None)
    if (
        auth_service is None
        or not hasattr(auth_service, "issue_csrf_token")
        or getattr(request.app.state, "settings", None) is None
    ):
        return ""
    cookie_value = read_session_cookie(request)
    if not cookie_value:
        return ""
    passive = request.method.upper() in {"GET", "HEAD"} and (
        request.headers.get("X-Crypidian-Background", "").strip() == "1"
        or request.query_params.get("background") == "1"
    )
    if passive:
        with passive_session_read():
            return str(await auth_service.issue_csrf_token(cookie_value))
    return str(await auth_service.issue_csrf_token(cookie_value))


@router.post(
    "/logout",
    dependencies=[permission_route(Permission.WORKSPACE_READ, csrf=CsrfMode.FORM)],
)
async def logout_form(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Đăng xuất phiên Admin Web hiện tại, xóa cookie và chuyển về trang đăng nhập."""
    del identity
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    await _auth_service(request).logout(read_session_cookie(request))
    settings = request.app.state.settings
    response = Response(
        status_code=303,
        headers={"Location": "/admin/login", "Cache-Control": "no-store"},
    )
    clear_session_cookie(response, settings)
    return response


def _recovery_login_page(
    request: Request,
    *,
    error: str | None = None,
    status_code: int | None = None,
    error_kind: str = "invalid",
    next_path: str | None = None,
) -> Response:
    token = secrets.token_urlsafe(32)
    templates = _templates(request)
    page = templates.TemplateResponse(
        request=request,
        name="admin/recovery_login.html",
        context={
            "identity": None,
            "csrf_token": token,
            "next_path": safe_next_path(next_path),
            "error": error,
            "error_title": LOGIN_ERROR_DETAILS.get(error_kind, LOGIN_ERROR_DETAILS["invalid"])[0],
            "error_hint": (
                "Kiểm tra mã không gian làm việc, email, mật khẩu và mã khôi phục một lần."
                if error_kind == "invalid"
                else LOGIN_ERROR_DETAILS.get(error_kind, LOGIN_ERROR_DETAILS["invalid"])[1]
            ),
        },
        status_code=status_code or (401 if error else 200),
    )
    page.headers["Cache-Control"] = "no-store"
    page.headers["Referrer-Policy"] = "no-referrer"
    _set_login_csrf_cookie(page, request, token)
    return page


@router.get(
    "/recovery-login",
    dependencies=[
        public_route(
            reason="Trang HTML đăng nhập khôi phục bằng mã recovery một lần; cấp login CSRF cookie."
        )
    ],
)
async def recovery_login_page(request: Request) -> Response:
    """Hiển thị form đăng nhập khôi phục bằng recovery code khi mất thiết bị Authenticator."""
    return _recovery_login_page(request, next_path=request.query_params.get(NEXT_PARAM))


@router.post(
    "/recovery-login",
    dependencies=[
        public_route(
            reason=(
                "Xử lý form đăng nhập khôi phục Admin Web với login CSRF cookie, "
                "mật khẩu, recovery code một lần và rate limit."
            ),
            csrf=CsrfMode.LOGIN_COOKIE,
        )
    ],
)
async def submit_recovery_login(request: Request) -> Response:
    """Xác thực mật khẩu + recovery code một lần, tạo phiên mới và chuyển tới /admin/account."""
    values = await _parse_form(request)
    cookie_token = request.cookies.get(_login_csrf_cookie_name(request), "")
    form_token = values.pop("csrf_token", "")
    next_path = safe_next_path(values.pop(NEXT_PARAM, ""))
    if not cookie_token or not form_token or not hmac.compare_digest(cookie_token, form_token):
        return _recovery_login_page(
            request,
            error=LOGIN_FORM_EXPIRED_MESSAGE,
            status_code=403,
            error_kind="expired",
            next_path=next_path,
        )
    try:
        credentials = RecoveryLoginRequest.model_validate(values)
    except ValidationError:
        return _recovery_login_page(
            request, error="Thông tin đăng nhập khôi phục không hợp lệ.", next_path=next_path
        )

    security_service = get_account_security_service(request)
    limiter = get_rate_limiter(request)
    address = client_address(request)
    normalized_email = credentials.email.strip().casefold()
    scope = login_account_scope(credentials.workspace_slug)
    decision = await check_rate_limit(limiter, address, normalized_email, account_scope=scope)
    if not decision.allowed:
        return _recovery_login_page(
            request,
            error="Thử lại sau khi hết thời gian giới hạn.",
            status_code=429,
            error_kind="rate_limited",
            next_path=next_path,
        )
    try:
        result = await security_service.recovery_login(
            workspace_slug=credentials.workspace_slug,
            email=normalized_email,
            password=credentials.password,
            recovery_code=credentials.recovery_code,
        )
    except AuthenticationFailure:
        await record_rate_limit_failure(limiter, address, normalized_email, account_scope=scope)
        return _recovery_login_page(
            request,
            error="Thông tin đăng nhập hoặc mã khôi phục không hợp lệ.",
            next_path=next_path,
        )
    await record_rate_limit_success(limiter, address, normalized_email, account_scope=scope)
    settings = request.app.state.settings
    target = next_path or "/admin/account?recovery_notice=1"
    response = Response(
        status_code=303,
        headers={
            "Location": target,
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
        },
    )
    set_session_cookie(
        response,
        settings,
        result.cookie_value,
        max_age=int(SESSION_LIFETIME.total_seconds()),
    )
    _clear_login_csrf_cookie(response, request)
    return response


_ROLE_LABELS_VI: dict[Role, str] = {
    Role.OWNER: "Chủ sở hữu (Owner)",
    Role.RISK_ADMIN: "Quản trị rủi ro (Risk Admin)",
    Role.STRATEGY_ADMIN: "Quản trị chiến lược (Strategy Admin)",
    Role.OPERATOR: "Vận hành (Operator)",
    Role.ANALYST_REVIEWER: "Phân tích & Đánh giá (Analyst Reviewer)",
}


def _principal_permissions(principal: Principal) -> list[str]:
    perms: set[str] = set()
    for role in principal.roles:
        for perm in ROLE_PERMISSIONS.get(role, frozenset()):
            perms.add(str(perm.value))
    return sorted(perms)


async def _render_account_page(
    request: Request,
    identity: AuthIdentity,
    *,
    status_code: int = 200,
    recovery_notice: bool = False,
    password_status: str | None = None,
    password_error: str | None = None,
    session_status: str | None = None,
    session_error: str | None = None,
    totp_setup: dict[str, str] | None = None,
    totp_status: str | None = None,
    totp_error: str | None = None,
    generated_recovery_codes: list[str] | None = None,
    recovery_error: str | None = None,
) -> Response:
    csrf_token = await issue_admin_csrf_token(request)
    sessions_raw = []
    auth_service = getattr(request.app.state, "auth_service", None)
    if auth_service is not None and hasattr(auth_service, "list_active_sessions"):
        sessions_raw = await auth_service.list_active_sessions(identity.principal)

    sessions = [
        {
            "id": str(item.id),
            "short_id": str(item.id)[:8],
            "created_at_text": local_minute(item.created_at),
            "last_seen_at_text": local_minute(item.last_seen_at),
            "expires_at_text": local_minute(item.expires_at),
            "is_current": bool(item.is_current),
        }
        for item in sessions_raw
    ]

    recovery_status: dict[str, Any] | None = None
    sec_service = getattr(request.app.state, "account_security_service", None)
    if sec_service is not None and hasattr(sec_service, "recovery_code_status"):
        try:
            recovery_status = await sec_service.recovery_code_status(identity.principal)
        except AccountSecurityError, HTTPException:
            recovery_status = None

    role_labels = [
        _ROLE_LABELS_VI.get(role, str(role.value))
        for role in sorted(identity.principal.roles, key=lambda r: r.value)
    ]
    mfa_verified_text = (
        local_minute(identity.principal.mfa_verified_at)
        if identity.principal.mfa_verified_at is not None
        else None
    )
    return _templates(request).TemplateResponse(
        request=request,
        name="admin/account.html",
        context={
            "identity": identity,
            "csrf_token": csrf_token,
            "role_labels": role_labels,
            "permissions": _principal_permissions(identity.principal),
            "mfa_verified_text": mfa_verified_text,
            "sessions": sessions,
            "recovery_notice": recovery_notice,
            "recovery_status": recovery_status,
            "password_status": password_status,
            "password_error": password_error,
            "session_status": session_status,
            "session_error": session_error,
            "totp_setup": totp_setup,
            "totp_status": totp_status,
            "totp_error": totp_error,
            "generated_recovery_codes": generated_recovery_codes,
            "recovery_error": recovery_error,
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@router.get("/account", dependencies=[permission_route(Permission.WORKSPACE_READ)])
async def account_page(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    recovery_notice: int = 0,
    password_changed: int = 0,
    session_revoked: int = 0,
    totp_rotated: int = 0,
) -> Response:
    """Trang Tài khoản & Bảo mật cá nhân cho mọi vai trò (đổi mật khẩu, 2FA, phiên)."""
    return await _render_account_page(
        request,
        identity,
        recovery_notice=bool(recovery_notice),
        password_status=(
            "Đã cập nhật mật khẩu thành công và thu hồi các phiên đăng nhập khác."
            if password_changed
            else None
        ),
        session_status="Đã thu hồi phiên đăng nhập." if session_revoked else None,
        totp_status=(
            "Đã kích hoạt ứng dụng xác thực 2FA mới và thu hồi các phiên khác."
            if totp_rotated
            else None
        ),
    )


@router.post(
    "/account/password",
    dependencies=[permission_route(Permission.WORKSPACE_READ, csrf=CsrfMode.FORM)],
)
async def change_account_password_form(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Đổi mật khẩu tài khoản hiện tại trên Admin Web (kiểm MFA gần đây & thu hồi phiên khác)."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    current_password = values.get("current_password", "")
    new_password = values.get("new_password", "")
    confirm_password = values.get("confirm_password", "")
    if not current_password or not new_password:
        return await _render_account_page(
            request,
            identity,
            status_code=422,
            password_error="Vui lòng nhập đầy đủ mật khẩu hiện tại và mật khẩu mới.",
        )
    if new_password != confirm_password:
        return await _render_account_page(
            request,
            identity,
            status_code=422,
            password_error="Mật khẩu mới và xác nhận mật khẩu không khớp.",
        )
    security_service = get_account_security_service(request)
    try:
        await security_service.change_password(
            identity.principal,
            current_password=current_password,
            new_password=new_password,
        )
    except AccountSecurityError as error:
        return await _render_account_page(
            request,
            identity,
            status_code=error.status_code,
            password_error=error.message,
        )
    return Response(
        status_code=303,
        headers={
            "Location": "/admin/account?password_changed=1",
            "Cache-Control": "no-store",
        },
    )


@router.post(
    "/account/sessions/{session_id}/revoke",
    dependencies=[permission_route(Permission.WORKSPACE_READ, csrf=CsrfMode.FORM)],
)
async def revoke_account_session_form(
    session_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Thu hồi một phiên đăng nhập đang hoạt động của chính người dùng."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    try:
        revoked = await _auth_service(request).revoke_session(
            identity.principal,
            session_id=session_id,
            reason="Thu hồi từ trang Tài khoản & Bảo mật",
        )
    except AuthenticationFailure as error:
        return await _render_account_page(
            request,
            identity,
            status_code=error.status_code,
            session_error=error.message,
        )
    if identity.principal.session_id == revoked.session_id:
        response = Response(
            status_code=303,
            headers={"Location": "/admin/login", "Cache-Control": "no-store"},
        )
        clear_session_cookie(response, request.app.state.settings)
        return response
    return Response(
        status_code=303,
        headers={
            "Location": "/admin/account?session_revoked=1",
            "Cache-Control": "no-store",
        },
    )


@router.post(
    "/account/totp/rotate",
    dependencies=[permission_route(Permission.WORKSPACE_READ, csrf=CsrfMode.FORM)],
)
async def initiate_account_totp_rotation_form(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Khởi tạo thiết lập / xoay vòng TOTP 2FA và render QR SVG nội bộ."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    current_password = values.get("current_password", "")
    current_code = values.get("current_code", "").strip() or None
    if not current_password:
        return await _render_account_page(
            request,
            identity,
            status_code=422,
            totp_error="Vui lòng nhập mật khẩu hiện tại để tạo mã 2FA mới.",
        )
    security_service = get_account_security_service(request)
    try:
        result = await security_service.initiate_totp_rotation(
            identity.principal,
            current_password=current_password,
            current_code=current_code,
        )
    except AccountSecurityError as error:
        return await _render_account_page(
            request,
            identity,
            status_code=error.status_code,
            totp_error=error.message,
        )
    setup_uri = str(result.get("mfa_setup_uri") or "")
    secret_values = parse_qs(urlsplit(setup_uri).query).get("secret", [])
    totp_setup = {
        "factor_id": str(result.get("factor_id") or ""),
        "mfa_setup_uri": setup_uri,
        "secret": secret_values[0] if secret_values else "",
        "qr_svg": render_qr_svg(setup_uri),
    }
    return await _render_account_page(
        request,
        identity,
        totp_setup=totp_setup,
    )


@router.post(
    "/account/totp/confirm",
    dependencies=[permission_route(Permission.WORKSPACE_READ, csrf=CsrfMode.FORM)],
)
async def confirm_account_totp_rotation_form(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Xác minh mã OTP 6 chữ số từ Authenticator mới để kích hoạt 2FA."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    raw_factor_id = values.get("factor_id", "").strip()
    code = values.get("code", "").strip()
    try:
        factor_id = UUID(raw_factor_id)
    except ValueError:
        return await _render_account_page(
            request,
            identity,
            status_code=422,
            totp_error="Mã định danh yếu tố TOTP không hợp lệ.",
        )
    if len(code) != 6 or not code.isdigit():
        return await _render_account_page(
            request,
            identity,
            status_code=422,
            totp_error="Mã xác thực 6 chữ số không hợp lệ.",
        )
    security_service = get_account_security_service(request)
    try:
        await security_service.confirm_totp_rotation(
            identity.principal,
            factor_id=factor_id,
            code=code,
        )
    except AccountSecurityError as error:
        return await _render_account_page(
            request,
            identity,
            status_code=error.status_code,
            totp_error=error.message,
        )
    return Response(
        status_code=303,
        headers={
            "Location": "/admin/account?totp_rotated=1",
            "Cache-Control": "no-store",
        },
    )


@router.post(
    "/account/recovery-codes/regenerate",
    dependencies=[permission_route(Permission.WORKSPACE_READ, csrf=CsrfMode.FORM)],
)
async def regenerate_account_recovery_codes_form(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Sinh bộ mã khôi phục mới (hiển thị plaintext đúng 1 lần, no-store)."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    current_password = values.get("current_password", "")
    if not current_password:
        return await _render_account_page(
            request,
            identity,
            status_code=422,
            recovery_error="Vui lòng nhập mật khẩu hiện tại để tạo lại mã khôi phục.",
        )
    security_service = get_account_security_service(request)
    try:
        result = await security_service.regenerate_recovery_codes(
            identity.principal,
            current_password=current_password,
        )
    except AccountSecurityError as error:
        return await _render_account_page(
            request,
            identity,
            status_code=error.status_code,
            recovery_error=error.message,
        )
    codes = [str(code) for code in (result.get("recovery_codes") or [])]
    return await _render_account_page(
        request,
        identity,
        generated_recovery_codes=codes,
    )


async def _parse_form(
    request: Request,
    *,
    max_bytes: int = 16_384,
    multi_value_fields: frozenset[str] = frozenset(),
) -> dict[str, str]:
    """Đọc form urlencoded giới hạn kích thước, từ chối field trùng để tránh nhập nhằng.

    Chỉ các trường trong `multi_value_fields` (multi-select) được lặp; giá trị được nối bằng
    xuống dòng để bộ phân tích danh sách hiện có xử lý như trước.
    """
    if (
        request.headers.get("content-type", "").split(";", 1)[0]
        != "application/x-www-form-urlencoded"
    ):
        raise HTTPException(status_code=415, detail="Chỉ nhận form urlencoded.")
    raw = await request.body()
    if len(raw) > max_bytes:
        raise HTTPException(status_code=413, detail="Form quá lớn.")
    try:
        values = parse_qs(raw.decode("utf-8"), keep_blank_values=True, strict_parsing=True)
    except (UnicodeDecodeError, ValueError) as error:
        raise HTTPException(status_code=400, detail="Form không hợp lệ.") from error
    if any(len(items) != 1 for key, items in values.items() if key not in multi_value_fields):
        raise HTTPException(status_code=422, detail="Form có trường lặp.")
    return {
        key: "\n".join(items) if key in multi_value_fields else items[0]
        for key, items in values.items()
    }


async def _verify_form_csrf(request: Request, values: dict[str, str]) -> None:
    from trading_bot.auth.dependencies import verify_request_origin

    try:
        # Form HTML trả về kèm `Referrer-Policy: no-referrer` có thể khiến trình duyệt gửi
        # `Origin: null` khi submit; synchronizer csrf_token + SameSite=Strict vẫn bắt buộc.
        verify_request_origin(request, allow_null_origin=True)
        await _auth_service(request).verify_csrf(
            read_session_cookie(request), values.get("csrf_token")
        )
    except AuthenticationFailure as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error


def _runtime_dict(row: Any) -> dict[str, Any]:
    return row.as_dict() if hasattr(row, "as_dict") else dict(row)


def _bot_view(bot: dict[str, Any], runtime: dict[str, Any] | None = None) -> AdminBotView:
    account = bot.get("account") or {}
    runtime = runtime or {}
    return AdminBotView(
        id=str(bot["id"]),
        name=str(bot["name"]),
        status=str(bot["status"]),
        account_mode=str(account.get("mode", "—")),
        account_status=str(account.get("status", "—")),
        readiness=str(runtime.get("readiness") or "UNKNOWN"),
        entry_state=str(runtime.get("entry_state") or "UNKNOWN"),
        entry_allowed=bool(runtime.get("entry_allowed", False)),
        control_revision=int(runtime.get("control_revision", 0)),
        needs_manual_enable=bool(runtime.get("needs_manual_enable", False)),
        symbol=str(bot["symbol"]) if bot.get("symbol") else None,
    )


def _control_error(error: BotRuntimeControlError) -> HTTPException:
    status_by_code = {
        "BOT_NOT_FOUND": 404,
        "CONTROL_PERMISSION_DENIED": 403,
        "RECENT_MFA_REQUIRED": 403,
        "CONTROL_REASON_REQUIRED": 422,
        "CONTROL_REVISION_CONFLICT": 409,
        "CONTROL_REVISION_REQUIRED": 409,
        "BOT_NOT_FLAT": 409,
        "BOT_ENABLE_NOT_READY": 409,
        "BOT_ENABLE_ACCOUNT_STATE_INVALID": 409,
        "BOT_ENABLE_WORKSPACE_KILLED": 409,
        "BOT_ENABLE_RECONCILIATION_REQUIRED": 409,
        "BOT_ENABLE_OPEN_INCIDENT": 409,
        "BOT_ENABLE_CONFIG_REQUIRED": 409,
        "RUNTIME_CONTROL_UNAVAILABLE": 503,
    }
    return HTTPException(
        status_code=status_by_code.get(error.reason_code, 409),
        detail="Thao tác vận hành bị từ chối.",
    )


async def _build_operations_health_data(
    *,
    workspace_id: str,
    runtime: list[dict[str, Any]],
    workspace: dict[str, Any],
    correlation_id: str,
    now_utc: datetime,
    request: Request | None = None,
    actor_membership_id: UUID | None = None,
    hide_scope_denied: bool = False,
    include_workers: bool = True,
) -> dict[str, Any]:
    """Tổng hợp ảnh chụp sức khỏe vận hành thật từ runtime và workspace hiện hành."""
    health_service = (
        getattr(request.app.state, "operational_health_service", None)
        if request is not None
        else None
    )
    if health_service is None and request is not None:
        session_factory = getattr(request.app.state, "session_factory", None) or getattr(
            request.app.state, "database_session_factory", None
        )
        if session_factory is not None:
            health_service = OperationalHealthService(session_factory)
    if health_service is not None:
        try:
            result = cast(
                "dict[str, Any]",
                await health_service.load_health_snapshot(
                    workspace_id=UUID(workspace_id),
                    actor_membership_id=actor_membership_id,
                    runtime=runtime,
                    workspace=workspace,
                    correlation_id=correlation_id,
                    now_utc=now_utc,
                ),
            )
        except AdminTelemetryScopeDenied as error:
            if not hide_scope_denied:
                raise HTTPException(
                    status_code=403,
                    detail="Bạn chưa có quyền xem telemetry vận hành trong phạm vi này.",
                ) from error
            return {}
        if include_workers:
            result["workers"] = await _collect_worker_readiness(
                request, workspace_id=UUID(workspace_id)
            )
        return result

    total_api_errors = sum(int(item.get("error_count", 0) or 0) for item in runtime)
    loss_snapshot = calculate_loss_windows(
        events=[],
        as_of=now_utc,
        policy=RISK_LOSS_WINDOW_POLICY,
    )
    telemetry = OperationalTelemetry(
        evaluated_at=now_utc,
        feed_age_seconds=None,
        daily_loss=None,
        drawdown_pct=None,
        consecutive_api_errors=total_api_errors,
        outbox_lag_seconds=None,
        clock_skew_ms=None,
        unprotected_exposure_count=None,
        reconciliation_discrepancy_count=None,
        unknown_order_count=None,
    )
    breaker_snapshot = CircuitBreakerEngine().evaluate(telemetry)
    health_snapshot = build_system_health_snapshot(
        service_name="crypidian-admin",
        environment="PAPER",
        correlation_id=correlation_id,
        breaker=breaker_snapshot,
        loss_windows=loss_snapshot,
        metadata={
            "workspace_id": workspace_id,
            "kill_state": str(workspace.get("kill_state", "ACTIVE")),
            "runtime_bot_count": len(runtime),
            "telemetry": telemetry.to_evidence(),
            "telemetry_available": False,
            "telemetry_source": "unavailable_no_db",
        },
        evaluated_at=now_utc,
    )
    payload = health_snapshot.to_dict()
    if include_workers:
        payload["workers"] = await _collect_worker_readiness(
            request, workspace_id=UUID(workspace_id)
        )
    return payload


async def _collect_worker_readiness(
    request: Request | None, *, workspace_id: UUID | None = None
) -> list[dict[str, Any]]:
    """Thu thập readiness reason-coded của các worker cho admin-web (CRY-375)."""
    from trading_bot.observability.readiness import WorkerReadinessReport, WorkerReadinessState

    if request is None:
        return []
    reports: list[dict[str, Any]] = []
    provider = getattr(request.app.state, "worker_readiness_provider", None)
    if callable(provider):
        provided = provider()
        if hasattr(provided, "__await__"):
            provided = await provided
        reports = [
            item.to_dict() if isinstance(item, WorkerReadinessReport) else dict(item)
            for item in provided
        ]
    else:
        for attr in (
            "market_signal_worker",
            "telegram_signal_worker",
            "telegram_trade_result_worker",
            "backtest_worker",
        ):
            worker = getattr(request.app.state, attr, None)
            if worker is not None and callable(getattr(worker, "readiness_snapshot", None)):
                snap = worker.readiness_snapshot()
                reports.append(
                    snap.to_dict() if isinstance(snap, WorkerReadinessReport) else dict(snap)
                )

    if workspace_id is not None:
        reader = getattr(request.app.state, "worker_heartbeat_reader", None)
        if reader is None:
            session_factory = getattr(request.app.state, "session_factory", None)
            if session_factory is not None:
                from trading_bot.application.ingestion_worker_heartbeat import (
                    WorkerHeartbeatReadService,
                )

                reader = WorkerHeartbeatReadService(session_factory)
        if reader is not None:
            persisted = await reader.list_readiness(workspace_id=workspace_id)
            by_component = {str(item.get("component")): item for item in reports}
            for item in persisted:
                by_component[item.component] = item.to_dict()
            reports = list(by_component.values())

    if not reports:
        # Khi admin-web chạy tách container, kiểm tra DB probe để báo rõ trạng thái kết nối.
        probe = getattr(request.app.state, "database_probe", None)
        db_ok = bool(await probe()) if callable(probe) else True
        if not db_ok:
            reports.append(
                WorkerReadinessReport(
                    component="worker_telemetry_store",
                    state=WorkerReadinessState.NOT_READY,
                    reason_code="DATABASE_UNAVAILABLE",
                    detail_vi="Admin-web không truy cập được cơ sở dữ liệu trạng thái worker.",
                ).to_dict()
            )
    return reports


@router.get(
    "",
    dependencies=[
        permission_route(
            Permission.WORKSPACE_READ,
            bot_scope=BotScopePolicy(BotPermission.READ, param_name=None, param_location="service"),
        )
    ],
)
async def dashboard(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Hiển thị trang tổng quan quản trị cho thành viên có phiên hợp lệ."""
    response.headers["Cache-Control"] = "no-store"
    principal = identity.principal
    try:
        operations = _operations(request, identity)

        async def _workspace_status() -> dict[str, Any]:
            if hasattr(operations, "workspace_status"):
                return _runtime_dict(await operations.workspace_status())
            return {"kill_state": "ACTIVE", "revision": 1}

        bots, runtime_raw, workspace, csrf_token = await asyncio.gather(
            _admin_service(request).list_bots(principal),
            operations.list_bots(),
            _workspace_status(),
            _auth_service(request).issue_csrf_token(read_session_cookie(request)),
        )
        runtime = [_runtime_dict(item) for item in runtime_raw]
    except BotAdminError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    runtime_by_id = {str(item["id"]): item for item in runtime}
    bot_views = [_bot_view(bot, runtime_by_id.get(str(bot["id"]))) for bot in bots]
    # Thống kê 30 ngày và biểu đồ hiệu suất đọc từ ledger PAPER; chỉ gồm bot đang bật mà
    # principal có quyền xem báo cáo. Lỗi quyền/báo cáo không làm hỏng phần điều khiển.
    report_end = datetime.now(UTC)
    report_start = report_end - timedelta(days=30)
    dashboard_reports: list[dict[str, Any]] = []
    metrics_loaded = False
    metrics_message = "Hãy thử lại sau hoặc xem báo cáo từng bot."
    active_bots = {bot.id: bot for bot in bot_views if bot.status in {"ENABLED", "ACTIVE"}}
    try:
        reports = await _reporting_service(request).get_dashboard_reports(
            BotReportQuery(
                workspace_id=principal.workspace_id,
                bot_id=None,
                start=report_start,
                end=report_end,
            ),
            principal,
            bot_ids=frozenset(UUID(bot_id) for bot_id in active_bots),
        )
        for report in reports:
            if str(report.bot_id) not in active_bots:
                continue
            payload = report.as_dict()
            dashboard_reports.append(
                {
                    "name": active_bots[str(report.bot_id)].name,
                    "bot_id": str(report.bot_id),
                    "totals": payload["totals"],
                    "trades": payload["trades"],
                }
            )
        metrics_loaded = True
    except BotReportError, HTTPException:
        dashboard_reports = []
    templates = _templates(request)
    return templates.TemplateResponse(
        request=request,
        name="admin/dashboard.html",
        context={
            "identity": identity,
            "bots": bot_views,
            "bot_count": len(bot_views),
            "ready_count": sum(bot.readiness == "READY" for bot in bot_views),
            "dashboard_reports": dashboard_reports,
            "dashboard_chart": _dashboard_performance_chart(dashboard_reports),
            "dashboard_live_help": _dashboard_live_help_payload(),
            "strategy_explainers": _strategy_explainers(dashboard_reports),
            "metrics_loaded": metrics_loaded,
            "metrics_message": metrics_message,
            "report_start": report_start,
            "report_end": report_end,
            "workspace": workspace,
            "csrf_token": csrf_token,
            "operations_health": await _build_operations_health_data(
                workspace_id=str(principal.workspace_id),
                runtime=runtime,
                workspace=workspace,
                correlation_id=f"dash-{uuid4().hex[:10]}",
                now_utc=report_end,
                request=request,
                actor_membership_id=principal.membership_id,
                hide_scope_denied=True,
            ),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get(
    "/api/dashboard/realtime",
    dependencies=[
        permission_route(
            Permission.WORKSPACE_READ,
            bot_scope=BotScopePolicy(BotPermission.READ, param_name=None, param_location="service"),
        )
    ],
)
async def dashboard_realtime(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    fp: str | None = None,
    since: str | None = None,
) -> dict[str, Any]:
    """Cung cấp dữ liệu cập nhật thời gian thực định kỳ (5s) cho Admin Dashboard.

    `fp` chỉ đánh dấu phần trạng thái bot và workspace. Đọc cầu dao mỗi lượt, kể cả khi
    phản hồi là `status: unchanged` đối với phần trạng thái bot và workspace.
    """
    response.headers["Cache-Control"] = "no-store"
    now_utc = datetime.now(UTC)
    now_vn = now_utc.astimezone(VN_TZ)

    principal = identity.principal
    try:
        bots = await _admin_service(request).list_bots(principal)
        operations = _operations(request, identity)
        runtime = [_runtime_dict(item) for item in await operations.list_bots()]
        workspace = (
            _runtime_dict(await operations.workspace_status())
            if hasattr(operations, "workspace_status")
            else {"kill_state": "ACTIVE", "revision": 1}
        )
    except BotAdminError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error

    runtime_by_id = {str(item["id"]): item for item in runtime}
    bot_views = [_bot_view(bot, runtime_by_id.get(str(bot["id"]))) for bot in bots]

    # Tính toán fingerprint để kiểm tra delta fetching
    current_fp_items = [
        str(workspace.get("revision", 1)),
        str(len(bots)),
    ]
    for b in bot_views:
        current_fp_items.append(f"{b.id}:{b.control_revision}:{b.status}:{b.readiness}")
    current_fingerprint = hashlib.sha256(":".join(current_fp_items).encode()).hexdigest()[:16]

    unchanged = fp == current_fingerprint
    operations_health = await _build_operations_health_data(
        workspace_id=str(principal.workspace_id),
        runtime=runtime,
        workspace=workspace,
        correlation_id=f"rt-{uuid4().hex[:10]}",
        now_utc=now_utc,
        request=request,
        actor_membership_id=principal.membership_id,
        hide_scope_denied=True,
        include_workers=not unchanged,
    )
    summary = {
        "fingerprint": current_fingerprint,
        "server_time": {
            "iso": now_utc.isoformat(),
            "vn": now_vn.strftime("%d/%m/%Y %H:%M:%S"),
            "vn_time": now_vn.strftime("%H:%M:%S"),
        },
        "bot_count": len(bot_views),
        "ready_count": sum(bot.readiness == "READY" for bot in bot_views),
    }
    if unchanged:
        breaker = operations_health.get("breaker")
        return summary | {
            "status": "unchanged",
            "operations_health": {
                "status": operations_health["status"],
                "evaluated_at": operations_health["evaluated_at"],
                "breaker": {
                    "state": breaker["state"],
                    "entry_allowed": breaker["entry_allowed"],
                },
            }
            if breaker
            else {},
        }

    # Thu thập tóm tắt hiệu suất nếu service báo cáo khả dụng
    metrics: dict[str, Any] = {}
    reporting_service = getattr(request.app.state, "bot_reporting_service", None)
    if reporting_service is not None:
        try:
            query = BotReportQuery(
                workspace_id=principal.workspace_id,
                bot_id=None,
                start=now_utc - timedelta(days=30),
                end=now_utc,
                mode=REPORT_MODE,
                report_version=REPORT_VERSION,
                scope=ReportScope.WORKSPACE,
            )
            report = await reporting_service.get_workspace_report(query, principal)
            if hasattr(report, "totals") and isinstance(report.totals, dict):
                total_closed = 0
                total_won = 0
                net_pnl = Decimal("0")
                for item in report.totals.values():
                    total_closed += getattr(item, "closed_trade_count", 0)
                    total_won += getattr(item, "winning_trade_count", 0)
                    net_pnl += getattr(item, "net_pnl", Decimal("0"))
                win_rate = (
                    round(float(total_won / total_closed * 100), 2) if total_closed > 0 else 0.0
                )
                metrics = {
                    "total_closed_trades": total_closed,
                    "net_pnl": str(net_pnl),
                    "win_rate": win_rate,
                }
            elif hasattr(report, "as_dict"):
                report_dict = report.as_dict()
                if "totals" in report_dict and isinstance(report_dict["totals"], dict):
                    total_closed = 0
                    total_won = 0
                    net_pnl = Decimal("0")
                    for item in report_dict["totals"].values():
                        total_closed += int(item.get("closed_trade_count", 0))
                        total_won += int(item.get("winning_trade_count", 0))
                        net_pnl += Decimal(str(item.get("net_pnl", "0")))
                    win_rate = (
                        round(float(total_won / total_closed * 100), 2) if total_closed > 0 else 0.0
                    )
                    metrics = {
                        "total_closed_trades": total_closed,
                        "net_pnl": str(net_pnl),
                        "win_rate": win_rate,
                    }
        except Exception:
            metrics = {}

    return summary | {
        "status": "updated",
        "workspace": workspace,
        "bots": [
            {
                "id": b.id,
                "name": b.name,
                "status": b.status,
                "account_mode": b.account_mode,
                "readiness": b.readiness,
                "entry_allowed": b.entry_allowed,
                "control_revision": b.control_revision,
            }
            for b in bot_views
        ],
        "metrics": metrics,
        "operations_health": operations_health,
    }


@router.get(
    "/dashboard/bots/{bot_id}/snapshot",
    response_class=JSONResponse,
    dependencies=[bot_scoped_route(BotPermission.REPORT_READ)],
)
async def dashboard_bot_snapshot(
    bot_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Đọc trạng thái và ledger PAPER của đúng bot, không cung cấp dữ liệu thị trường."""
    try:
        runtime = _runtime_dict(await _operations(request, identity).bot_status(bot_id))
        report_end = datetime.now(UTC)
        report_start = report_end - timedelta(days=30)
        report = (
            await _reporting_service(request).get_bot_report(
                BotReportQuery(
                    workspace_id=identity.principal.workspace_id,
                    bot_id=bot_id,
                    start=report_start,
                    end=report_end,
                    scope=ReportScope.BOT,
                ),
                identity.principal,
            )
        ).as_dict()
    except BotRuntimeControlError as error:
        status = 404 if error.reason_code in {"BOT_NOT_FOUND", "CONTROL_PERMISSION_DENIED"} else 503
        raise HTTPException(status_code=status, detail="Không thể tải ảnh chụp bot.") from error
    except BotReportError as error:
        status = 404 if error.status_code in {403, 404} else 503
        raise HTTPException(status_code=status, detail="Không thể tải ảnh chụp bot.") from error
    except SQLAlchemyError as error:
        raise HTTPException(status_code=503, detail="Không thể tải ảnh chụp bot.") from error

    # Chỉ chuyển các giá trị trình bày; không chuyển account, lineage hoặc ORM ra HTTP.
    runtime_fields = (
        "entry_state",
        "control_revision",
        "readiness",
        "readiness_reason_code",
        "workspace_kill_state",
        "workspace_control_revision",
        "entry_allowed",
    )
    trade_fields = ("trade_id", "symbol", "side", "quote_asset", "opened_at")
    closed_fields = trade_fields + (
        "closed_at",
        "gross_pnl",
        "fee_total",
        "funding_total",
        "slippage_total",
        "total_cost",
        "net_pnl",
    )
    metric_fields = {key for key, _label, _currency in METRICS} | {
        "quote_asset",
        "winning_trade_count",
        "losing_trade_count",
        "breakeven_trade_count",
        "total_cost",
    }
    recent_trades = sorted(
        report["trades"],
        key=lambda trade: (trade["closed_at"], trade["trade_id"]),
        reverse=True,
    )[:10]
    # Vốn ban đầu là phần bổ sung: lỗi đọc không được làm hỏng cả ảnh chụp.
    account_seed: dict[str, Any] | None = None
    seed_reader = getattr(_reporting_service(request), "get_account_seed", None)
    if callable(seed_reader):
        try:
            account_seed = await seed_reader(
                BotReportQuery(
                    workspace_id=identity.principal.workspace_id,
                    bot_id=bot_id,
                    start=report_start,
                    end=report_end,
                    scope=ReportScope.BOT,
                ),
                identity.principal,
            )
        except BotReportError, SQLAlchemyError:
            account_seed = None
    return JSONResponse(
        {
            "observed_at": datetime.now(UTC).isoformat(),
            "source": "PAPER_LEDGER",
            "bot": {
                "id": str(bot_id),
                "name": runtime.get("name"),
                "status": runtime.get("status"),
            },
            "runtime": {key: runtime.get(key) for key in runtime_fields},
            "account": (
                {
                    "quote_asset": account_seed["quote_asset"],
                    "initial_equity": account_seed["initial_equity"],
                }
                if account_seed
                else None
            ),
            "window": {"start": report_start.isoformat(), "end": report_end.isoformat()},
            "totals": {
                asset: {key: value for key, value in totals.items() if key in metric_fields}
                for asset, totals in report["totals"].items()
            },
            "open_trades": [
                {key: trade[key] for key in trade_fields if key in trade}
                for trade in report["open_trades"]
            ],
            "recent_closed_trades": [
                {key: trade[key] for key in closed_fields if key in trade}
                for trade in recent_trades
            ],
        },
        headers={"Cache-Control": "no-store"},
    )


def _strategy_explainers(reports: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Giải thích cách mỗi bot ra quyết định, chỉ từ release đã ghi trong lệnh thật.

    Nguồn: `entry_reason` của các lệnh trong báo cáo 30 ngày (release, mã lý do, giải thích,
    giá tham chiếu, thời điểm tín hiệu) và metadata của release trong catalog sản phẩm (tên,
    tóm tắt quy tắc, khung thời gian, chỉ báo). Bot chưa có lệnh thì không suy đoán chiến lược.
    """
    from trading_bot.application.strategy_catalog import strategy_registry
    from trading_bot.application.strategy_market_requirements import (
        entry_timeframe_for_release,
        feature_requirements_for_release,
    )

    registry = strategy_registry()
    explainers: dict[str, dict[str, Any]] = {}
    for report in reports:
        trades = sorted(
            report.get("trades") or [],
            key=lambda trade: str(trade.get("opened_at") or ""),
            reverse=True,
        )
        releases: dict[str, dict[str, Any]] = {}
        signals: list[dict[str, Any]] = []
        symbols: set[str] = set()
        for trade in trades:
            reason = trade.get("entry_reason")
            reason = reason if isinstance(reason, dict) else {}
            release_id = str(reason.get("strategy_release_id") or "")
            symbols.add(str(trade.get("symbol") or ""))
            if release_id and release_id not in releases:
                entry: dict[str, Any] = {"release_id": release_id}
                try:
                    release = registry.get_release(release_id)
                except LookupError:
                    entry["unknown"] = True
                else:
                    entry.update(
                        strategy_id=release.strategy_id,
                        name_vi=release.name_vi,
                        rule_summary_vi=release.rule_summary_vi,
                        status=release.status,
                        recipe_version=release.recipe_version,
                        content_hash=release.content_hash[:12],
                    )
                entry["timeframe"] = entry_timeframe_for_release(release_id)
                try:
                    features = feature_requirements_for_release(release_id)
                except ValueError:
                    features = {}
                entry["features"] = [
                    f"{timeframe}: {', '.join(names)}" for timeframe, names in features.items()
                ]
                releases[release_id] = entry
            if len(signals) < 5 and reason:
                signals.append(
                    {
                        "symbol": trade.get("symbol"),
                        "side": trade.get("side"),
                        "signal_at": reason.get("signal_at") or trade.get("opened_at"),
                        "reason_code": reason.get("reason_code"),
                        "detail_vi": reason.get("detail_vi"),
                        "reference_price": reason.get("reference_price"),
                        "exit_reason": trade.get("exit_reason"),
                        "net_pnl": trade.get("net_pnl"),
                        "quote_asset": trade.get("quote_asset"),
                    }
                )
        explainers[str(report["bot_id"])] = {
            "name": report.get("name"),
            "releases": list(releases.values()),
            "symbols": sorted(symbol for symbol in symbols if symbol),
            "signals": signals,
        }
    return explainers


def _dashboard_live_help_payload() -> dict[str, dict[str, str]]:
    """Xuất chú giải từ `metric_help.HELP` cho vùng tổng `dashboard-live.js` (CRY-200 / UI-1)."""
    from trading_bot.admin.metric_help import HELP

    keys = [key for key, _title, _monetary in METRICS] + ["total_equity"]
    payload: dict[str, dict[str, str]] = {}
    for key in keys:
        entry = HELP.get(key)
        if entry is None:
            continue
        payload[key] = {
            "title_vi": entry.title_vi,
            "definition_vi": entry.definition_vi,
            "formula_vi": entry.formula_vi,
            "reading_vi": entry.reading_vi,
            "limits_vi": entry.limits_vi,
        }
    return payload


def _dashboard_performance_chart(reports: list[dict[str, Any]]) -> dict[str, Any]:
    """Tạo equity USDT, marker có giải thích và danh sách trade cùng nguồn ledger."""
    series: list[dict[str, Any]] = []
    trade_events: list[dict[str, Any]] = []
    for report in reports:
        events: list[tuple[datetime, int, dict[str, Any], str]] = []
        for trade in report["trades"]:
            if trade.get("quote_asset") != "USDT":
                continue
            entry_reason = trade.get("entry_reason")
            entry_reason = entry_reason if isinstance(entry_reason, dict) else {}
            strategy_id = entry_reason.get("strategy_id") or "Chưa có dữ liệu"
            entry_detail = (
                entry_reason.get("detail_vi")
                or entry_reason.get("reason_code")
                or "Chưa có dữ liệu"
            )
            exit_reason = trade.get("exit_reason") or ""
            exit_reason_vi = _exit_reason_label_vi(exit_reason)
            trade_events.append(
                {
                    "bot_name": report["name"],
                    "trade_id": trade["trade_id"],
                    "symbol": trade["symbol"],
                    "side": trade["side"],
                    "opened_at": trade["opened_at"],
                    "closed_at": trade["closed_at"],
                    "net_pnl": trade["net_pnl"],
                    "quote_asset": trade["quote_asset"],
                    "strategy_id": strategy_id,
                    "entry_detail_vi": entry_detail,
                    "exit_reason": exit_reason or "Chưa có dữ liệu",
                    "exit_reason_vi": exit_reason_vi,
                }
            )
            events.append((datetime.fromisoformat(trade["opened_at"]), 0, trade, "ENTRY"))
            events.append((datetime.fromisoformat(trade["closed_at"]), 1, trade, "EXIT"))
        running = Decimal("0")
        values_by_time: dict[int, Decimal] = {}
        markers: list[dict[str, Any]] = []
        for occurred_at, _order, trade, event_type in sorted(
            events, key=lambda event: (event[0], event[1], event[2]["trade_id"])
        ):
            timestamp = int(occurred_at.timestamp())
            if event_type == "EXIT":
                running += Decimal(trade["net_pnl"])
            values_by_time[timestamp] = running
            is_entry = event_type == "ENTRY"
            is_long = trade["side"] == "LONG"
            upward = is_long if is_entry else not is_long
            net_pnl = Decimal(trade["net_pnl"])
            exit_label = {
                "STOP_LOSS": "SL",
                "TAKE_PROFIT": "TP",
                "TIME_STOP": "TIME",
                "OPPOSING_SIGNAL": "ĐẢO",
                "CHANNEL_EXIT": "KÊNH",
                "FEATURE_EXIT": "CHỈ BÁO",
                "DELIST_EXIT": "GỠ",
            }.get(trade.get("exit_reason") or "", "ĐÓNG")
            entry_reason = trade.get("entry_reason")
            entry_reason = entry_reason if isinstance(entry_reason, dict) else {}
            strategy_id = entry_reason.get("strategy_id") or "Chưa có dữ liệu"
            entry_detail = (
                entry_reason.get("detail_vi")
                or entry_reason.get("reason_code")
                or "Chưa có dữ liệu"
            )
            exit_reason_vi = _exit_reason_label_vi(trade.get("exit_reason"))
            markers.append(
                {
                    "time": timestamp,
                    "position": "belowBar" if upward else "aboveBar",
                    "shape": "arrowUp" if upward else "arrowDown",
                    "color": (
                        MARKET_UP_COLOR
                        if (is_entry and is_long) or (not is_entry and net_pnl > 0)
                        else MARKET_DOWN_COLOR
                        if (is_entry and not is_long) or (not is_entry and net_pnl < 0)
                        else MARKET_FLAT_COLOR
                    ),
                    "text": f"Vào {trade['symbol']}"
                    if is_entry
                    else f"{exit_label} {'+' if net_pnl > 0 else ''}{number2_vi(net_pnl)} USDT",
                    "title": (
                        f"Vào {trade['symbol']} theo {trade['side']}; "
                        f"thời điểm {occurred_at.isoformat()}; chiến thuật {strategy_id}; "
                        f"vì sao bắt tín hiệu: {entry_detail}"
                        if is_entry
                        else (
                            f"Đóng {trade['symbol']} lúc {occurred_at.isoformat()}; "
                            f"lý do: {exit_reason_vi}; PnL ròng {net_pnl} USDT; "
                            f"chiến thuật vào lệnh {strategy_id}"
                        )
                    ),
                }
            )
        points = [
            {"time": time, "value": float(value)} for time, value in sorted(values_by_time.items())
        ]
        if points:
            series.append({"name": report["name"], "data": points, "markers": markers})
    trade_events.sort(key=lambda event: (event["closed_at"], event["trade_id"]), reverse=True)
    return {"quote_asset": "USDT", "series": series, "events": trade_events[:50]}


def _exit_reason_label_vi(reason: object) -> str:
    """Dịch mã đóng vị thế đã lưu, giữ nguyên mã chưa được biết."""
    labels = {
        "STOP_LOSS": "Dừng lỗ",
        "TRAILING_STOP": "Dừng lỗ trượt (Trailing)",
        "TAKE_PROFIT": "Chốt lời",
        "TAKE_PROFIT_1": "Chốt lời bậc 1 (TP1)",
        "TAKE_PROFIT_2": "Chốt lời bậc 2 (TP2)",
        "TAKE_PROFIT_3": "Chốt lời bậc 3 (TP3)",
        "TIME_STOP": "Đóng theo thời gian",
        "OPPOSING_SIGNAL": "Tín hiệu ngược chiều",
        "CHANNEL_EXIT": "Thoát theo kênh giá",
        "FEATURE_EXIT": "Thoát theo chỉ báo",
        "FLATTEN_OPERATION": "Đóng theo thao tác quản trị",
        "DELIST_EXIT": "Đóng trước khi Binance gỡ hợp đồng",
    }
    if not isinstance(reason, str) or not reason:
        return "Chưa có dữ liệu"
    return labels.get(reason, reason)


@router.get(
    "/bots",
    dependencies=[
        permission_route(
            Permission.WORKSPACE_READ,
            bot_scope=BotScopePolicy(BotPermission.READ, param_name=None, param_location="service"),
        )
    ],
)
async def bot_list(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Danh sách bot đã được BotConfigAdminService lọc theo workspace/grant."""
    response.headers["Cache-Control"] = "no-store"
    try:
        bots, runtime_raw = await asyncio.gather(
            _admin_service(request).list_bots(identity.principal),
            _operations(request, identity).list_bots(),
        )
        runtime = [_runtime_dict(item) for item in runtime_raw]
    except BotAdminError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    runtime_by_id = {str(item["id"]): item for item in runtime}
    templates = _templates(request)
    return templates.TemplateResponse(
        request=request,
        name="admin/bots.html",
        context={
            "identity": identity,
            "bots": [_bot_view(bot, runtime_by_id.get(str(bot["id"]))) for bot in bots],
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get(
    "/bots/new",
    dependencies=[owner_route(denied_detail="Chỉ owner được tạo bot.")],
)
async def create_bot_page(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Form tạo account PAPER; quyền owner/MFA vẫn được kiểm lại bởi application service."""
    try:
        csrf_token = await _auth_service(request).issue_csrf_token(read_session_cookie(request))
    except AuthenticationFailure as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    templates = _templates(request)
    return templates.TemplateResponse(
        request=request,
        name="admin/bot_create.html",
        context={
            "identity": identity,
            "csrf_token": csrf_token,
            "max_notional_choices": _max_notional_choices("10000"),
        },
        headers={"Cache-Control": "no-store"},
    )


def _max_notional_choices(selected: str) -> object:
    """Mốc giới hạn danh nghĩa cho form tạo bot; giá trị lạ đã gửi vẫn được giữ để sửa."""
    return preset_choices(BOT_MAX_NOTIONAL_PRESETS, selected, formatter="number")


@router.post(
    "/bots/new",
    dependencies=[owner_route(csrf=CsrfMode.FORM, denied_detail="Chỉ owner được tạo bot.")],
)
async def create_bot_form(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Xử lý form tạo bot bằng service hiện có; CSRF được xác minh trước mutation."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    try:
        body = CreateBotRequest.model_validate(
            {"name": values.get("name"), "max_notional": values.get("max_notional")}
        )
    except ValidationError as error:
        fields = {str(item["loc"][0]) for item in error.errors() if item.get("loc")}
        messages = [CREATE_BOT_FIELD_ERRORS[f] for f in ("name", "max_notional") if f in fields]
        return _create_bot_form_response(
            request, identity, values, messages or ["Thông tin tạo bot không hợp lệ."]
        )
    try:
        with http_step_up_scope(request, form_values=values):
            bot, _created = await _admin_service(request).create_bot(
                identity.principal,
                name=body.name,
                max_notional=Decimal(body.max_notional),
            )
    except ActionChallengeError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    except BotAdminError as error:
        if error.status_code in {409, 422}:
            # Lỗi nghiệp vụ người dùng sửa được: hiện lại form kèm giá trị đã nhập.
            return _create_bot_form_response(
                request, identity, values, [error.message], status_code=error.status_code
            )
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    return Response(status_code=303, headers={"Location": f"/admin/bots/{bot['id']}"})


CREATE_BOT_FIELD_ERRORS = {
    "name": (
        "Tên bot bắt đầu bằng chữ hoặc số, chỉ gồm chữ không dấu, số, khoảng trắng, "
        "dấu chấm, gạch dưới, gạch ngang (tối đa 120 ký tự)."
    ),
    "max_notional": "Giới hạn giá trị danh nghĩa phải lớn hơn 0 và là số thập phân hợp lệ.",
}


def _create_bot_form_response(
    request: Request,
    identity: AuthIdentity,
    values: dict[str, str],
    errors: list[str],
    *,
    status_code: int = 422,
) -> Response:
    """Hiện lại form tạo bot với lỗi và giá trị đã nhập (Jinja tự escape); giữ CSRF đã gửi."""
    return _templates(request).TemplateResponse(
        request=request,
        name="admin/bot_create.html",
        status_code=status_code,
        context={
            "identity": identity,
            "csrf_token": values.get("csrf_token", ""),
            "form_errors": errors,
            "form_values": {
                "name": values.get("name", ""),
                "max_notional": values.get("max_notional", ""),
            },
            "max_notional_choices": _max_notional_choices(values.get("max_notional", "")),
        },
        headers={"Cache-Control": "no-store"},
    )


BOT_DETAIL_CHART_TIMEFRAME = "1h"
# Vai trò được gắn nhãn ca giao dịch cho rà soát huấn luyện lại.
RETRAINING_LABEL_ROLES = frozenset({Role.OWNER, Role.STRATEGY_ADMIN, Role.ANALYST_REVIEWER})
RETRAINING_LABEL_TRADE_FIELDS = (
    "symbol",
    "side",
    "quote_asset",
    "opened_at",
    "closed_at",
    "gross_pnl",
    "fee_total",
    "funding_total",
    "slippage_total",
    "net_pnl",
    "exit_reason",
    "holding_duration_seconds",
    "entry_reason",
    "fills",
    "lineage",
)
BOT_DETAIL_RECENT_TRADE_LIMIT = 10


def _fill_summary(fills: object, role: str) -> tuple[str | None, str | None]:
    """Trả (khối lượng, giá bình quân gia quyền) của các fill theo vai trò, lấy từ ledger.

    Không có fill hợp lệ thì trả `None` để giao diện ghi "chưa có dữ liệu" thay vì số 0.
    """
    quantity = Decimal("0")
    notional = Decimal("0")
    if isinstance(fills, list):
        for fill in fills:
            if not isinstance(fill, dict) or fill.get("role") != role:
                continue
            try:
                fill_quantity = Decimal(str(fill.get("quantity")))
                fill_price = Decimal(str(fill.get("price")))
            except InvalidOperation:
                continue
            if not fill_quantity.is_finite() or not fill_price.is_finite() or fill_quantity <= 0:
                continue
            quantity += fill_quantity
            notional += fill_quantity * fill_price
    if quantity <= 0:
        return None, None
    return format(quantity.normalize(), "f"), format((notional / quantity).normalize(), "f")


async def _approved_trade_plans(
    service: Any, query: BotReportQuery, principal: Principal, trades: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """Kế hoạch đã duyệt theo `trade_id`; là nguồn thật cho SL/TP, đòn bẩy và chi phí dự trù.

    Lỗi quyền/đọc không làm hỏng trang: thiếu kế hoạch thì hậu kiểm ghi quy tắc "chưa kiểm được".
    """
    trade_ids: list[UUID] = []
    for trade in trades:
        try:
            trade_ids.append(UUID(str(trade.get("trade_id"))))
        except ValueError:
            continue
    if not trade_ids:
        return {}
    try:
        plans = await service.get_trade_plan_summaries(query, principal, trade_ids=trade_ids)
    except BotReportError, HTTPException, SQLAlchemyError:
        return {}
    if not isinstance(plans, dict):
        return {}
    return {str(trade_id): plan for trade_id, plan in plans.items() if isinstance(plan, dict)}


def _recent_trade_view(trade: dict[str, Any], plan: dict[str, Any] | None = None) -> dict[str, Any]:
    """Dựng một dòng lịch sử lệnh cho Bot Detail chỉ từ trường có trong ledger PAPER."""
    post_mortem = evaluate_trade_post_mortem(trade, plan=plan)
    entry_reason = trade.get("entry_reason")
    entry_reason = entry_reason if isinstance(entry_reason, dict) else {}
    quantity, entry_price = _fill_summary(trade.get("fills"), "ENTRY")
    _exit_quantity, exit_price = _fill_summary(trade.get("fills"), "EXIT")
    quote_asset = str(trade.get("quote_asset") or "")
    return {
        "trade_id": str(trade.get("trade_id")),
        "symbol": str(trade.get("symbol") or ""),
        "side": str(trade.get("side") or ""),
        "quote_asset": quote_asset,
        "quantity": quantity,
        "entry_price": entry_price,
        "exit_price": exit_price,
        "net_pnl": trade.get("net_pnl"),
        "closed_at": trade.get("closed_at"),
        "exit_reason": trade.get("exit_reason"),
        "exit_reason_vi": _exit_reason_label_vi(trade.get("exit_reason")),
        "strategy_id": entry_reason.get("strategy_id"),
        "entry_detail_vi": entry_reason.get("detail_vi"),
        "fee_total": trade.get("fee_total"),
        "funding_total": trade.get("funding_total"),
        "slippage_total": trade.get("slippage_total"),
        "quality": post_mortem.classification.value,
        "is_deviant": post_mortem.is_deviant,
        "deviant_reason": post_mortem.deviation_reason,
    }


def _format_drawdown_breaker_view(state: Any) -> dict[str, Any]:
    """Chuyển DrawdownBreakerState sang dict hiển thị kèm hướng dẫn mở lại (CRY-197)."""
    drawdown_pct = state.drawdown_fraction * Decimal("100")
    max_drawdown_pct = state.max_drawdown_fraction * Decimal("100")
    return {
        "tripped": bool(state.tripped),
        "drawdown_pct": f"{drawdown_pct:.2f}%",
        "max_drawdown_pct": f"{max_drawdown_pct:.2f}%",
        "peak_equity": str(state.peak_equity),
        "current_equity": str(state.current_equity),
        "baseline_at": state.baseline_at.isoformat() if state.baseline_at else None,
        "policy_version": str(state.policy_version),
        "resume_guidance_vi": (
            "Cầu dao sụt vốn đã ngắt mạch và đang chặn mở vị thế mới (thoát lệnh bảo vệ vẫn "
            "hoạt động). Để mở lại: kiểm tra nguyên nhân sụt vốn, sau đó bấm «Tạm dừng» rồi "
            "«Tiếp tục» bot (yêu cầu xác thực MFA gần đây và ghi rõ lý do) để đặt mốc đỉnh vốn mới."
        ),
    }


async def _load_bot_drawdown_breaker(
    request: Request,
    principal: Principal,
    bot_id: UUID,
    bot: dict[str, Any],
) -> dict[str, Any] | None:
    """Đọc trạng thái ngắt mạch sụt vốn thật cho trang chi tiết bot (CRY-197)."""
    raw_account = bot.get("account") if isinstance(bot, dict) else None
    raw_account_id = raw_account.get("id") if isinstance(raw_account, dict) else None
    account_id: UUID | None = None
    if raw_account_id:
        try:
            account_id = UUID(str(raw_account_id))
        except ValueError:
            account_id = None

    provider = getattr(request.app.state, "bot_drawdown_breaker_provider", None)
    if provider is not None:
        try:
            state = await provider.load_bot_drawdown_breaker(
                workspace_id=principal.workspace_id,
                bot_id=bot_id,
                account_id=account_id,
            )
            return _format_drawdown_breaker_view(state) if state is not None else None
        except Exception:  # noqa: BLE001 — trang chi tiết bot chỉ đọc, không được hỏng vì breaker
            return None

    session_factory = getattr(request.app.state, "database_session_factory", None)
    if session_factory is None or account_id is None:
        return None

    from types import SimpleNamespace

    from trading_bot.adapters.database.repositories.account_equity import AccountEquityRepository
    from trading_bot.adapters.database.repositories.workspace_settings import (
        WorkspaceSettingsRepository,
    )
    from trading_bot.application.outbox import UnitOfWork
    from trading_bot.application.paper_market_context import (
        PostgresPaperDecisionContextProvider,
    )
    from trading_bot.application.workspace_risk import mark_policy_from
    from trading_bot.domain.risk.drawdown_breaker import drawdown_policy_for

    now = datetime.now(UTC)
    try:
        async with UnitOfWork(
            session_factory,
            workspace_id=principal.workspace_id,
            actor_membership_id=principal.membership_id,
            snapshot_read_only=True,
        ) as uow:
            published = await WorkspaceSettingsRepository(uow.session).load_effective_config(
                workspace_id=principal.workspace_id
            )
            if published is None:
                return None
            settings = published.settings
            equity = await AccountEquityRepository(uow.session).load_paper_equity_snapshot(
                workspace_id=principal.workspace_id,
                bot_id=bot_id,
                account_id=account_id,
                as_of=now,
                max_equity_age=timedelta(seconds=settings.risk.max_equity_age_seconds),
                max_mark_age=timedelta(seconds=settings.risk.max_mark_age_seconds),
                mark_policy=mark_policy_from(settings),
            )
            if not equity.known or not equity.seed_capital:
                return None
            ctx_provider = PostgresPaperDecisionContextProvider(
                session_factory, workspace_id=principal.workspace_id
            )
            state = await ctx_provider._drawdown_breaker(
                uow.session,
                SimpleNamespace(account_id=account_id, bot_id=bot_id),
                as_of=now,
                equity=equity.equity_amount,
                seed=equity.seed_capital,
                policy=drawdown_policy_for(settings.risk.max_drawdown_fraction),
            )
            return _format_drawdown_breaker_view(state)
    except Exception:  # noqa: BLE001 — lỗi DB/chưa seed chỉ ẩn khối breaker, không làm hỏng trang
        return None


async def _get_bot_trading_data(
    request: Request,
    principal: Principal,
    bot_id: UUID,
) -> dict[str, Any]:
    """Tổng hợp chỉ số, vị thế mở, lệnh gần đây và nến cho Bot Detail từ ledger PAPER.

    Mọi giá trị đều đọc từ báo cáo bot 30 ngày và kho nến nội bộ. Khi chưa có nguồn hoặc
    principal không có quyền báo cáo, hàm trả trạng thái rỗng; không dựng số liệu mẫu.
    PAPER chưa có mark-to-market nên vị thế mở không có giá tham chiếu hay PnL chưa chốt.
    """
    empty: dict[str, Any] = {
        "data_available": False,
        "metrics": None,
        "positions": [],
        "recent_trades": [],
        "chart_data": None,
    }
    reporting_service = getattr(request.app.state, "bot_reporting_service", None)
    if reporting_service is None:
        return empty
    now_utc = datetime.now(UTC)
    query = BotReportQuery(
        workspace_id=principal.workspace_id,
        bot_id=bot_id,
        start=now_utc - timedelta(days=30),
        end=now_utc,
        scope=ReportScope.BOT,
    )
    try:
        report = (await reporting_service.get_bot_report(query, principal)).as_dict()
    except BotReportError, HTTPException, SQLAlchemyError:
        return empty

    totals_by_asset = report.get("totals") or {}
    quote_asset = "USDT" if "USDT" in totals_by_asset else next(iter(sorted(totals_by_asset)), None)
    totals = totals_by_asset.get(quote_asset, {}) if quote_asset is not None else {}
    open_trades = [trade for trade in report.get("open_trades") or [] if isinstance(trade, dict)]
    metrics: dict[str, Any] = {
        "quote_asset": quote_asset,
        "other_quote_assets": sorted(asset for asset in totals_by_asset if asset != quote_asset),
        "open_positions_count": len(open_trades),
        "closed_trade_count": totals.get("closed_trade_count", 0),
        "win_rate_percent": totals.get("win_rate_percent"),
        "profit_factor": totals.get("profit_factor"),
        "expectancy_per_trade": totals.get("expectancy_per_trade"),
        "net_pnl": totals.get("net_pnl"),
        "max_drawdown": totals.get("max_drawdown"),
    }
    positions = [
        {
            "trade_id": str(trade.get("trade_id")),
            "symbol": str(trade.get("symbol") or ""),
            "side": str(trade.get("side") or ""),
            "quote_asset": str(trade.get("quote_asset") or ""),
            "opened_at": trade.get("opened_at"),
        }
        for trade in open_trades
    ]
    closed_trades = sorted(
        (trade for trade in report.get("trades") or [] if isinstance(trade, dict)),
        key=lambda trade: (str(trade.get("closed_at")), str(trade.get("trade_id"))),
        reverse=True,
    )[:BOT_DETAIL_RECENT_TRADE_LIMIT]
    plans = await _approved_trade_plans(reporting_service, query, principal, closed_trades)
    recent_trades = [
        _recent_trade_view(trade, plans.get(str(trade.get("trade_id")))) for trade in closed_trades
    ]

    chart_data: dict[str, Any] | None = None
    if closed_trades:
        try:
            chart = await reporting_service.get_trade_chart(
                query,
                principal,
                trade_id=UUID(str(closed_trades[0]["trade_id"])),
                timeframe=BOT_DETAIL_CHART_TIMEFRAME,
            )
        except BotReportError, HTTPException, SQLAlchemyError, KeyError, ValueError:
            chart = None
        # Chỉ vẽ khi kho nến nội bộ thật sự có dữ liệu cho giao dịch gần nhất.
        if chart and chart.get("bars"):
            chart_data = chart
    return {
        "data_available": True,
        "metrics": metrics,
        "positions": positions,
        "recent_trades": recent_trades,
        "chart_data": chart_data,
    }


@router.get(
    "/api/bots/{bot_id}/realtime",
    dependencies=[bot_scoped_route(BotPermission.READ)],
)
async def bot_detail_realtime(
    bot_id: UUID,
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    fp: str | None = None,
    since: str | None = None,
) -> dict[str, Any]:
    """Cung cấp dữ liệu cập nhật thời gian thực định kỳ (5s) cho Bot Detail view.

    Hỗ trợ delta fetching thông qua tham số `fp` (fingerprint) và `since`. Khi không
    có thay đổi trạng thái hoặc vị thế, server trả về phản hồi siêu nhẹ `status: unchanged`.
    """
    response.headers["Cache-Control"] = "no-store"
    now_utc = datetime.now(UTC)
    now_vn = now_utc.astimezone(VN_TZ)

    try:
        bot = await _admin_service(request).get_bot(identity.principal, bot_id=bot_id)
        runtime = _runtime_dict(await _operations(request, identity).bot_status(bot_id))
    except BotAdminError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    except BotRuntimeControlError as error:
        if error.reason_code == "BOT_NOT_FOUND":
            raise HTTPException(status_code=404, detail="Không tìm thấy bot.") from error
        raise HTTPException(status_code=503, detail="Không thể tải trạng thái bot.") from error

    bot_view = _bot_view(bot, runtime)

    open_positions_count: int | None = None
    reporting_service = getattr(request.app.state, "bot_reporting_service", None)
    if reporting_service is not None:
        try:
            open_positions_count = await reporting_service.count_open_trades(
                identity.principal, bot_id
            )
        except BotReportError, SQLAlchemyError, RuntimeError:
            # Người chỉ có quyền xem trạng thái bot không được suy ra số liệu báo cáo.
            open_positions_count = None

    # Tính toán fingerprint kiểm tra delta fetching
    current_fp_items = [
        str(bot_view.control_revision),
        str(bot_view.status),
        str(bot_view.readiness),
        str(bot_view.entry_state),
        str(bot_view.entry_allowed),
        str(open_positions_count),
    ]
    current_fingerprint = hashlib.sha256(":".join(current_fp_items).encode()).hexdigest()[:16]

    if fp is not None and fp == current_fingerprint:
        return {
            "status": "unchanged",
            "fingerprint": current_fingerprint,
            "server_time": {
                "iso": now_utc.isoformat(),
                "vn": now_vn.strftime("%d/%m/%Y %H:%M:%S"),
                "vn_time": now_vn.strftime("%H:%M:%S"),
            },
            "bot_id": str(bot_id),
        }

    trading_data = await _get_bot_trading_data(request, identity.principal, bot_id)

    return {
        "status": "updated",
        "fingerprint": current_fingerprint,
        "server_time": {
            "iso": now_utc.isoformat(),
            "vn": now_vn.strftime("%d/%m/%Y %H:%M:%S"),
            "vn_time": now_vn.strftime("%H:%M:%S"),
        },
        "bot": {
            "id": bot_view.id,
            "name": bot_view.name,
            "status": bot_view.status,
            "account_mode": bot_view.account_mode,
            "account_status": bot_view.account_status,
            "readiness": bot_view.readiness,
            "entry_state": bot_view.entry_state,
            "entry_allowed": bot_view.entry_allowed,
            "control_revision": bot_view.control_revision,
            "needs_manual_enable": bot_view.needs_manual_enable,
            "symbol": bot_view.symbol,
        },
        "data_available": trading_data["data_available"],
        "metrics": trading_data["metrics"],
        "positions": trading_data["positions"],
        "recent_trades": trading_data["recent_trades"],
        "chart_data": trading_data["chart_data"],
    }


async def _root_universe(request: Request, principal: Principal) -> dict[str, Any]:
    """Universe và release mặc định của cấu hình gốc để giới hạn ô chọn overlay.

    Không đọc được (thiếu service, chưa có cấu hình, lỗi DB) thì trả rỗng: ô chọn dùng danh mục
    đầy đủ và máy chủ vẫn từ chối overlay vượt cấu hình gốc khi kiểm định.
    """
    service = getattr(request.app.state, "settings_admin_service", None)
    if service is None:
        return {}
    try:
        current = await service.get_current(principal)
    except SQLAlchemyError, PermissionError, LookupError, TypeError, ValueError:
        return {}
    settings = (current or {}).get("settings") or {}
    market = settings.get("market_data") or {}
    strategy = settings.get("strategy") or {}
    return {
        "symbols": tuple(str(item) for item in market.get("symbols") or ()),
        "timeframes": tuple(str(item) for item in market.get("timeframes") or ()),
        "default_release": str(strategy.get("default_release") or ""),
    }


def _telegram_delivery_policy_context(signal_state: Any) -> dict[str, Any]:
    """Chuẩn bị dữ liệu biểu mẫu chính sách giao nhận Telegram cho trang chi tiết bot."""
    policy = getattr(signal_state, "delivery_policy", None)
    if not isinstance(policy, TelegramDeliveryPolicy):
        policy = TelegramDeliveryPolicy()
    payload = policy.as_dict()
    saved_types = set(policy.notification_types)
    timezones = list(TELEGRAM_POLICY_TIMEZONES)
    if policy.timezone_name not in timezones:
        timezones.append(policy.timezone_name)
    return {
        "cooldown_minutes": payload["cooldown_minutes"],
        "max_per_hour": payload["max_per_hour"],
        "max_per_day": payload["max_per_day"],
        "quiet_hours_start": payload["quiet_hours_start"] or "",
        "quiet_hours_end": payload["quiet_hours_end"] or "",
        "timezone_name": policy.timezone_name,
        "timezones": tuple(timezones),
        "notification_types": tuple(
            {
                "value": code,
                "label": label,
                "checked": code in saved_types,
            }
            for code, label in TELEGRAM_NOTIFICATION_TYPE_OPTIONS
        ),
    }


def _signal_filter_choices(signal_state: Any) -> dict[str, Any] | None:
    """Danh sách chọn cho bộ lọc tín hiệu Telegram, đánh dấu giá trị đã lưu."""
    filters = getattr(signal_state, "filters", None)
    if filters is None:
        return None
    saved = filters.as_dict()
    return {
        "symbols": coin_choices(saved["symbols"]),
        "timeframes": timeframe_choices(saved["timeframes"]),
        "directions": direction_choices(saved["directions"]),
        "strategy_ids": strategy_id_choices(saved["strategy_ids"]),
        "setup_codes": setup_code_choices(saved["setup_codes"]),
    }


def _filter_published_release_choices(
    choices: tuple[Choice, ...], published_release_ids: tuple[str, ...] | None
) -> tuple[Choice, ...]:
    """Giới hạn ô chọn release của bot theo các bản đã công bố trong workspace (SC-3)."""
    if published_release_ids is None:
        return choices
    allowed = set(published_release_ids)
    filtered: list[Choice] = []
    for item in choices:
        if not item.value or item.value in allowed:
            filtered.append(item)
        elif item.selected:
            label = (
                item.label if "(ngoài danh mục)" in item.label else f"{item.label} (chưa công bố)"
            )
            filtered.append(Choice(value=item.value, label=label, selected=True, data=item.data))
    return tuple(filtered)


def _overlay_form_choices(
    overlay: dict[str, Any],
    root: dict[str, Any],
    *,
    published_release_ids: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Ô chọn cho bản nháp overlay, điền sẵn theo bản nháp hoặc bản đang công bố."""
    strategy = overlay.get("strategy") or {}
    universe = overlay.get("universe") or {}
    root_symbols = root.get("symbols") or None
    root_timeframes = root.get("timeframes") or None
    default_release = root.get("default_release") or ""
    inherit = (
        f"Kế thừa cấu hình gốc ({default_release})" if default_release else "Kế thừa cấu hình gốc"
    )
    raw_releases = release_choices(str(strategy.get("release_id") or ""), inherit_label=inherit)
    return {
        "releases": _filter_published_release_choices(raw_releases, published_release_ids),
        "symbols": coin_choices(tuple(universe.get("symbols") or ()), only=root_symbols),
        "timeframes": timeframe_choices(
            tuple(universe.get("timeframes") or ()), only=root_timeframes
        ),
        "risk": risk_fields(dict(overlay.get("risk") or {})),
        "root_limited": bool(root_symbols),
        "has_parameters": bool(strategy.get("parameters")),
        "exit": _exit_form(overlay, default_release),
    }


EXIT_FORM_FIELDS = (
    ("stop_atr_multiple", "Stop-loss (× ATR)"),
    ("trailing_atr_multiple", "Trailing stop (× ATR)"),
    ("take_profit_atr_multiple", "Take-profit tối đa (× ATR)"),
    ("max_hold_bars", "Giữ tối đa (số nến)"),
)


def _exit_review(
    draft: dict[str, Any] | None,
    published: dict[str, Any] | None,
    backtests: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Bản nháp có đổi khối ``exit``: trạng thái backtest bắt buộc (gate thật ở service)."""
    if draft is None:
        return None
    before = dict((published or {}).get("overlay") or {}).get("exit") or {}
    after = dict(draft.get("overlay") or {}).get("exit") or {}
    if before == after:
        return None
    record = next(
        (
            item
            for item in backtests
            if item.get("source") == "OWNER_DRAFT" and item.get("draft_id") == draft.get("id")
        ),
        None,
    )
    return {"before": before, "after": after, "backtest": record}


def _ladder_text(steps: Any) -> str:
    """Thang TP dạng "1:0.5, 2:0.5" (bội số R : tỷ lệ khối lượng)."""
    parts = []
    for step in steps:
        r_value = step["r_multiple"] if isinstance(step, dict) else step.r_multiple
        fraction = step["fraction"] if isinstance(step, dict) else step.fraction
        parts.append(
            f"{decimal_text(Decimal(str(r_value)))}:{decimal_text(Decimal(str(fraction)))}"
        )
    return ", ".join(parts)


def _exit_form(overlay: dict[str, Any], default_release: str) -> dict[str, Any]:
    """CRY-428: ô ghi đè thoát lệnh — chỉ trường release vốn có; rỗng = kế thừa release."""
    from trading_bot.application.exit_policy_catalog import policy_for_release

    release = str((overlay.get("strategy") or {}).get("release_id") or default_release)
    policy = policy_for_release(release) if release else None
    current = dict(overlay.get("exit") or {})
    fields: list[dict[str, Any]] = []
    ladder: dict[str, Any] | None = None
    if policy is not None:
        for name, label in EXIT_FORM_FIELDS:
            base = getattr(policy, name)
            if base is None:
                continue
            fields.append(
                {
                    "name": name,
                    "label": label,
                    "value": "" if current.get(name) is None else str(current[name]),
                    "base": str(base) if name == "max_hold_bars" else decimal_text(base),
                }
            )
        if policy.ladder:
            current_ladder = current.get("ladder") or {}
            ladder = {
                "value": _ladder_text(current_ladder.get("steps") or ()),
                "base": _ladder_text(policy.ladder),
                "breakeven": bool(
                    current_ladder.get("breakeven_after_first", policy.breakeven_after_first)
                ),
            }
    return {
        "release": release,
        "fields": fields,
        "ladder": ladder,
        "has_override": bool(current),
        "stop_fixed": policy is not None and policy.stop_atr_multiple is None,
    }


@router.get(
    "/bots/{bot_id}",
    dependencies=[bot_scoped_route(BotPermission.READ)],
)
async def bot_detail(
    bot_id: UUID,
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    draft_validation: str | None = None,
    signal_filter_error: str | None = None,
    signal_policy_error: str | None = None,
    signal_policy_saved: str | None = None,
    ai_proposal: str | None = None,
    ai_proposal_error: str | None = None,
) -> Response:
    """Chi tiết bot; service dùng cùng lỗi 404 cho bot không tồn tại/ngoài grant."""
    response.headers["Cache-Control"] = "no-store"
    try:
        bot = await _admin_service(request).get_bot(identity.principal, bot_id=bot_id)
        signal_service = getattr(request.app.state, "telegram_signal_subscription_service", None)

        async def _load_signal_state() -> Any:
            if signal_service is None:
                return None
            return await signal_service.get_state(identity.principal, bot_id=bot_id)

        reporting = getattr(request.app.state, "bot_reporting_service", None)
        signal_loader = getattr(reporting, "get_latest_signal", None)

        async def _load_latest_signal() -> dict[str, Any] | None:
            if reporting is None or not inspect.iscoroutinefunction(signal_loader):
                return None
            try:
                loaded = await signal_loader(identity.principal, bot_id=bot_id)
                return dict(loaded) if isinstance(loaded, Mapping) else {}
            except BotReportError, HTTPException, SQLAlchemyError, ValueError:
                return None

        async def _load_bot_control_permissions() -> frozenset[BotPermission]:
            operations = _operations(request, identity)
            loader = getattr(operations, "bot_control_permissions", None)
            if callable(loader):
                return frozenset(await loader(bot_id))
            return frozenset(
                permission
                for permission in (BotPermission.RUNTIME_PAUSE, BotPermission.RUNTIME_RESUME)
                if role_allows_bot_permission(
                    identity.principal.roles & WORKSPACE_BOT_ROLES, permission
                )
            )

        (
            ai_proposals,
            runtime_raw,
            csrf_token,
            signal_state,
            trading_data,
            drawdown_breaker,
            signal_view,
            root_universe,
            bot_control_permissions,
        ) = await asyncio.gather(
            _ai_proposals(request, identity, bot_id),
            _operations(request, identity).bot_status(bot_id),
            _auth_service(request).issue_csrf_token(read_session_cookie(request)),
            _load_signal_state(),
            _get_bot_trading_data(request, identity.principal, bot_id),
            _load_bot_drawdown_breaker(request, identity.principal, bot_id, bot),
            _load_latest_signal(),
            _root_universe(request, identity.principal),
            _load_bot_control_permissions(),
        )
        runtime = _runtime_dict(runtime_raw)
    except BotAdminError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    except BotRuntimeControlError as error:
        if error.reason_code == "BOT_NOT_FOUND":
            raise HTTPException(status_code=404, detail="Không tìm thấy bot.") from error
        raise HTTPException(status_code=503, detail="Không thể tải trạng thái bot.") from error
    except AuthenticationFailure as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    except TelegramSignalSubscriptionError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error

    bot_view = _bot_view(bot, runtime)
    decision_insights: dict[str, Any] = {"narrative": [], "missing_vi": None}
    if signal_view is not None:
        try:
            latest_dec = signal_view.get("latest_decision")
            latest_card = signal_view.get("card")
            from trading_bot.domain.strategy.setup_progress import (
                format_setup_missing_vi,
                setup_progress,
            )

            setup_view: dict[str, Any] | None = None
            if latest_dec is not None:
                setup_view = setup_progress(
                    strategy_release_id=str(latest_dec.get("strategy_release_id") or "—"),
                    decisions=[latest_dec],
                    bonus=(),
                    now=datetime.now(UTC),
                )
            decision_insights = {
                "narrative": decision_narrative(latest_dec, setup=setup_view, card=latest_card),
                "missing_vi": format_setup_missing_vi(setup_view) if setup_view else None,
            }
        except ValueError:
            decision_insights = {"narrative": [], "missing_vi": None}

    templates = _templates(request)
    versions = bot.get("versions", [])
    published = next((item for item in versions if item.get("status") == "PUBLISHED"), None)
    draft = next((item for item in versions if item.get("status") == "DRAFT"), None)
    current_overlay = dict((draft or published or {}).get("overlay") or {})
    exit_review = _exit_review(draft, published, ai_proposals)
    published_release_ids: tuple[str, ...] | None = None
    release_service = _strategy_release_service(request)
    if release_service.has_workspace_state(identity.principal.workspace_id):
        try:
            published_release_ids = await release_service.list_published_release_ids(
                identity.principal
            )
        except SQLAlchemyError, StrategyReleaseAdminError:
            published_release_ids = None
    bot_strategy_id = str(current_overlay.get("strategy_id") or "").strip()
    bot_strategy_card_id: str | None = None
    if bot_strategy_id:
        from trading_bot.application.strategy_catalog import PRODUCT_CARD_IDS

        if bot_strategy_id in PRODUCT_CARD_IDS:
            bot_strategy_card_id = bot_strategy_id
    return templates.TemplateResponse(
        request=request,
        name="admin/bot_detail.html",
        context={
            "identity": identity,
            "is_owner": Role.OWNER in identity.principal.roles,
            "can_pause": role_allows_bot_permission(
                identity.principal.roles, BotPermission.RUNTIME_PAUSE
            ),
            "can_resume": role_allows_bot_permission(
                identity.principal.roles, BotPermission.RUNTIME_RESUME
            ),
            "can_config_write": role_allows_bot_permission(
                identity.principal.roles, BotPermission.CONFIG_WRITE
            ),
            "can_config_publish": role_allows_bot_permission(
                identity.principal.roles, BotPermission.CONFIG_PUBLISH
            ),
            "bot": bot_view,
            "can_pause_bot": BotPermission.RUNTIME_PAUSE in bot_control_permissions,
            "can_resume_bot": BotPermission.RUNTIME_RESUME in bot_control_permissions,
            "bot_strategy_card_id": bot_strategy_card_id,
            "csrf_token": csrf_token,
            "config_parent_version_id": published.get("id", "") if published else "",
            "config_draft": draft,
            "config_draft_json": json.dumps(draft.get("overlay", {}), ensure_ascii=False, indent=2)
            if draft
            else '{\n  "schema_version": 1\n}',
            "draft_validation": draft_validation,
            "signal_filter_error": signal_filter_error,
            "signal_policy_error": "invalid" if signal_policy_error == "invalid" else None,
            "signal_policy_saved": signal_policy_saved == "1",
            "ai_proposals": ai_proposals,
            "ai_proposal_status": "created" if ai_proposal == "created" else None,
            # Chỉ hiển thị lỗi mẫu đã biết (tránh chèn văn bản tùy ý qua query string).
            "ai_proposal_error": _AI_PROPOSAL_ERRORS.get(ai_proposal_error or ""),
            "telegram_signal_state": signal_state,
            "signal_filter_choices": _signal_filter_choices(signal_state),
            "telegram_delivery_policy": _telegram_delivery_policy_context(signal_state),
            "overlay_form": _overlay_form_choices(
                current_overlay,
                root_universe,
                published_release_ids=published_release_ids,
            ),
            "exit_review": exit_review,
            "decision_insights": decision_insights,
            "drawdown_breaker": drawdown_breaker,
            "trading_data_available": trading_data["data_available"],
            "metrics": trading_data["metrics"],
            "positions": trading_data["positions"],
            "recent_trades": trading_data["recent_trades"],
            "chart_data": trading_data["chart_data"],
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post(
    "/bots/{bot_id}/telegram-signals",
    dependencies=[bot_scoped_route(BotPermission.READ, csrf=CsrfMode.FORM)],
)
async def set_bot_telegram_signals_form(
    bot_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Bật/tắt cảnh báo tín hiệu Telegram; thao tác này không gửi hoặc ghi lệnh."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    raw_enabled = values.get("enabled")
    if raw_enabled not in {"true", "false"}:
        raise HTTPException(status_code=422, detail="Trạng thái đăng ký tín hiệu không hợp lệ.")
    service = getattr(request.app.state, "telegram_signal_subscription_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="Đăng ký tín hiệu Telegram chưa sẵn sàng.")
    try:
        await service.set_enabled(
            identity.principal, bot_id=bot_id, enabled=(raw_enabled == "true")
        )
    except TelegramSignalSubscriptionError as error:
        message = str(error)
        status = 404 if "Không tìm thấy bot" in message else 409
        raise HTTPException(status_code=status, detail=message) from error
    return Response(
        status_code=303,
        headers={"Location": f"/admin/bots/{bot_id}", "Cache-Control": "no-store"},
    )


@router.post(
    "/bots/{bot_id}/telegram-signal-filters",
    dependencies=[bot_scoped_route(BotPermission.READ, csrf=CsrfMode.FORM)],
)
async def set_bot_telegram_signal_filters_form(
    bot_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Lưu allowlist signal của chính thành viên; không kích hoạt giao dịch."""
    values = await _parse_form(request, max_bytes=65_536, multi_value_fields=SIGNAL_FILTER_FIELDS)
    await _verify_form_csrf(request, values)
    try:
        filters = TelegramSignalFilters(
            symbols=_parse_filter_values(values.get("symbols", "")),
            timeframes=_parse_filter_values(values.get("timeframes", "")),
            directions=_parse_filter_values(values.get("directions", "")),
            strategy_ids=_parse_filter_values(values.get("strategy_ids", "")),
            setup_codes=_parse_filter_values(values.get("setup_codes", "")),
        )
    except ValueError:
        return Response(
            status_code=303,
            headers={
                "Location": f"/admin/bots/{bot_id}?signal_filter_error=invalid",
                "Cache-Control": "no-store",
            },
        )

    service = getattr(request.app.state, "telegram_signal_subscription_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="Đăng ký tín hiệu Telegram chưa sẵn sàng.")
    try:
        await service.set_filters(identity.principal, bot_id=bot_id, filters=filters)
    except TelegramSignalSubscriptionError as error:
        message = str(error)
        status = 404 if "Không tìm thấy bot" in message else 409
        raise HTTPException(status_code=status, detail=message) from error
    return Response(
        status_code=303,
        headers={"Location": f"/admin/bots/{bot_id}", "Cache-Control": "no-store"},
    )


@router.post(
    "/bots/{bot_id}/telegram-delivery-policy",
    dependencies=[bot_scoped_route(BotPermission.READ, csrf=CsrfMode.FORM)],
)
async def set_bot_telegram_delivery_policy_form(
    bot_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Lưu chính sách giao nhận Telegram (giờ yên lặng, cooldown, trần tin, loại thông báo)."""
    values = await _parse_form(
        request,
        max_bytes=65_536,
        multi_value_fields=SIGNAL_POLICY_MULTI_FIELDS,
    )
    await _verify_form_csrf(request, values)
    try:
        cooldown_minutes = int(values.get("cooldown_minutes", "90").strip())
        max_per_hour = int(values.get("max_per_hour", "6").strip())
        max_per_day = int(values.get("max_per_day", "24").strip())
        quiet_start = values.get("quiet_hours_start", "").strip() or None
        quiet_end = values.get("quiet_hours_end", "").strip() or None
        timezone_name = values.get("timezone_name", "").strip() or "Asia/Ho_Chi_Minh"
        if values.get("notification_types_present") == "1":
            notification_types = _parse_filter_values(values.get("notification_types", ""))
        else:
            notification_types = ALL_NOTIFICATION_TYPES
        policy = TelegramDeliveryPolicy(
            cooldown=timedelta(minutes=cooldown_minutes),
            max_per_hour=max_per_hour,
            max_per_day=max_per_day,
            quiet_hours_start=quiet_start,
            quiet_hours_end=quiet_end,
            timezone_name=timezone_name,
            notification_types=notification_types,
        )
    except ValueError:
        return Response(
            status_code=303,
            headers={
                "Location": f"/admin/bots/{bot_id}?signal_policy_error=invalid",
                "Cache-Control": "no-store",
            },
        )

    service = getattr(request.app.state, "telegram_signal_subscription_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="Đăng ký tín hiệu Telegram chưa sẵn sàng.")
    try:
        await service.set_delivery_policy(identity.principal, bot_id=bot_id, delivery_policy=policy)
    except TelegramSignalSubscriptionError as error:
        message = str(error)
        status = 404 if "Không tìm thấy bot" in message else 409
        raise HTTPException(status_code=status, detail=message) from error
    return Response(
        status_code=303,
        headers={
            "Location": f"/admin/bots/{bot_id}?signal_policy_saved=1",
            "Cache-Control": "no-store",
        },
    )


SIGNAL_FILTER_FIELDS = frozenset(
    {"symbols", "timeframes", "directions", "strategy_ids", "setup_codes"}
)
SIGNAL_POLICY_MULTI_FIELDS = frozenset({"notification_types"})
TELEGRAM_POLICY_TIMEZONES: tuple[str, ...] = (
    "Asia/Ho_Chi_Minh",
    "UTC",
    "America/New_York",
    "Europe/London",
    "Asia/Tokyo",
)
TELEGRAM_NOTIFICATION_TYPE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("CANDIDATE", "Tín hiệu mới (CANDIDATE)"),
    ("INVALIDATION", "Mất hiệu lực setup (INVALIDATION)"),
    ("EXPIRED", "Hết hạn trước khi gửi (EXPIRED)"),
    ("PAPER_TRADE_OPENED", "Mở lệnh PAPER (PAPER_TRADE_OPENED)"),
    ("PAPER_TRADE_CLOSED", "Đóng lệnh PAPER (PAPER_TRADE_CLOSED)"),
)
OVERLAY_MULTI_FIELDS = frozenset({"universe_symbols", "universe_timeframes"})


def _parse_filter_values(raw: str) -> tuple[str, ...]:
    """Nhận danh sách tối đa 100 giá trị, ngăn cách bằng dấu phẩy hoặc dòng mới."""
    values = tuple(value.strip() for value in re.split(r"[,\r\n]+", raw) if value.strip())
    if len(values) > 100:
        raise ValueError("Một allowlist chỉ được có tối đa 100 giá trị.")
    return values


@router.post(
    "/bots/{bot_id}/config-drafts",
    dependencies=[bot_scoped_route(BotPermission.CONFIG_WRITE, csrf=CsrfMode.FORM)],
)
async def create_config_draft_form(
    bot_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    values = await _parse_form(request, multi_value_fields=OVERLAY_MULTI_FIELDS)
    await _verify_form_csrf(request, values)
    try:
        if values.get("overlay_source") == "json":
            payload = json.loads(values.get("overlay_json", ""))
        else:
            payload = _overlay_from_form(values)
        overlay = BotConfigOverlay.model_validate(payload)
        parent_id_value = values.get("expected_parent_version_id", "").strip()
        parent_id = UUID(parent_id_value) if parent_id_value else None
    except (ValueError, TypeError) as error:
        raise HTTPException(
            status_code=422, detail="Overlay hoặc version cha không hợp lệ."
        ) from error
    try:
        await _admin_service(request).create_draft(
            identity.principal,
            bot_id=bot_id,
            overlay=overlay,
            expected_parent_version_id=parent_id,
        )
    except BotAdminError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    return Response(status_code=303, headers={"Location": f"/admin/bots/{bot_id}"})


def _overlay_from_form(values: dict[str, str]) -> dict[str, Any]:
    """Dựng overlay v1 từ ô chọn; ô để "Kế thừa" (rỗng) không được đưa vào overlay."""
    overlay: dict[str, Any] = {"schema_version": 1}
    release_id = values.get("strategy_release_id", "").strip()
    if release_id:
        overlay["strategy"] = {"release_id": release_id}
    universe: dict[str, Any] = {}
    for field, key in (("universe_symbols", "symbols"), ("universe_timeframes", "timeframes")):
        items = _parse_filter_values(values.get(field, ""))
        if items:
            universe[key] = list(items)
    if universe:
        overlay["universe"] = universe
    risk: dict[str, Any] = {}
    for name, *_rest in RISK_FIELD_SPECS:
        raw = values.get(f"risk_{name}", "").strip()
        if not raw:
            continue
        if name == "max_positions":
            if not raw.isdigit():
                raise ValueError("Số vị thế tối đa phải là số nguyên dương.")
            risk[name] = int(raw)
        else:
            risk[name] = raw
    if risk:
        overlay["risk"] = risk
    exit_block = _exit_from_form(values)
    if exit_block:
        overlay["exit"] = exit_block
    htf_filter = values.get("higher_timeframe_filter", "").strip()
    if htf_filter:
        overlay["schema_version"] = 2
        overlay["higher_timeframe_filter"] = htf_filter
    return overlay


def _exit_from_form(values: dict[str, str]) -> dict[str, Any]:
    """Ô thoát lệnh để trống = kế thừa release; thang TP dạng "1:0.5, 2:0.5"."""
    exit_block: dict[str, Any] = {}
    for name, _label in EXIT_FORM_FIELDS:
        raw = values.get(f"exit_{name}", "").strip()
        if not raw:
            continue
        if name == "max_hold_bars":
            if not raw.isdigit():
                raise ValueError("Số nến giữ tối đa phải là số nguyên dương.")
            exit_block[name] = int(raw)
        else:
            exit_block[name] = raw.replace(",", ".")
    ladder_raw = values.get("exit_ladder", "").strip()
    if ladder_raw:
        steps = []
        for part in ladder_raw.replace(";", ",").split(","):
            if not part.strip():
                continue
            r_text, separator, fraction_text = part.partition(":")
            if not separator:
                raise ValueError("Thang TP phải có dạng R:tỷ lệ, ví dụ 1:0.5, 2:0.5.")
            steps.append({"r_multiple": r_text.strip(), "fraction": fraction_text.strip()})
        exit_block["ladder"] = {
            "steps": steps,
            "breakeven_after_first": values.get("exit_ladder_breakeven") == "on",
        }
    return exit_block


async def _ai_proposals(
    request: Request, identity: AuthIdentity, bot_id: UUID
) -> list[dict[str, Any]]:
    """Mục phụ "Đề xuất AI đã backtest": lỗi đọc không được làm hỏng trang chi tiết bot."""
    try:
        rows = await _admin_service(request).list_proposal_backtests(
            identity.principal, bot_id=bot_id
        )
    except Exception as error:  # noqa: BLE001
        logger.warning("Không đọc được đề xuất AI của bot. error=%s", type(error).__name__)
        return []
    return rows if isinstance(rows, list) else []


_AI_PROPOSAL_ERRORS = {
    "stale": "Cấu hình bot đã đổi so với bản gốc đã backtest; cần backtest lại trước khi áp.",
    "verdict": "Kết luận backtest không cho phép tạo bản nháp (kém hơn hoặc không backtest được).",
    "mfa": "Đề xuất đổi khối rủi ro: cần xác thực MFA gần đây rồi thử lại.",
    "permission": "Không đủ quyền tạo bản nháp cho bot này.",
    "conflict": "Không tạo được bản nháp (đã có bản nháp hoặc cấu hình vừa đổi). Tải lại trang.",
    "invalid": "Cấu hình đề xuất không hợp lệ với lược đồ hoặc giới hạn rủi ro gốc.",
    "missing": "Không tìm thấy kết quả backtest đề xuất.",
}


def _ai_proposal_error_code(error: BotAdminError) -> str:
    message = error.message
    if error.status_code == 404:
        return "missing"
    if "MFA" in message:
        return "mfa"
    if error.status_code == 403:
        return "permission"
    if "backtest lại" in message:
        return "stale"
    if "Kết luận" in message:
        return "verdict"
    if error.status_code == 422 or error.errors:
        return "invalid"
    return "conflict"


@router.post(
    "/bots/{bot_id}/ai-proposals/{backtest_id}/draft",
    dependencies=[bot_scoped_route(BotPermission.CONFIG_WRITE, csrf=CsrfMode.FORM)],
)
async def create_draft_from_ai_proposal_form(
    bot_id: UUID,
    backtest_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """AI-3: tạo bản nháp từ đề xuất AI đã backtest; owner vẫn kiểm định + công bố (MFA)."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    try:
        await _admin_service(request).create_draft_from_proposal(
            identity.principal, bot_id=bot_id, backtest_id=backtest_id
        )
    except BotAdminError as error:
        code = _ai_proposal_error_code(error)
        return Response(
            status_code=303,
            headers={"Location": f"/admin/bots/{bot_id}?ai_proposal_error={code}#ai-proposals"},
        )
    return Response(
        status_code=303,
        headers={"Location": f"/admin/bots/{bot_id}?ai_proposal=created#ai-proposals"},
    )


@router.post(
    "/bots/{bot_id}/config-drafts/{draft_id}/validate",
    dependencies=[bot_scoped_route(BotPermission.CONFIG_WRITE, csrf=CsrfMode.FORM)],
)
async def validate_config_draft_form(
    bot_id: UUID,
    draft_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    try:
        result = await _admin_service(request).validate_draft(
            identity.principal, bot_id=bot_id, draft_id=draft_id
        )
    except BotAdminError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    validation = "valid" if result.get("valid") else "invalid"
    return Response(
        status_code=303,
        headers={"Location": f"/admin/bots/{bot_id}?draft_validation={validation}"},
    )


@router.post(
    "/bots/{bot_id}/config-drafts/{draft_id}/publish",
    dependencies=[bot_scoped_route(BotPermission.CONFIG_PUBLISH, csrf=CsrfMode.FORM)],
)
async def publish_config_draft_form(
    bot_id: UUID,
    draft_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    try:
        expected_revision = int(values.get("expected_revision", ""))
    except ValueError as error:
        raise HTTPException(status_code=422, detail="Cần revision bản nháp.") from error
    if expected_revision < 1:
        raise HTTPException(status_code=422, detail="Revision bản nháp không hợp lệ.")
    try:
        with http_step_up_scope(request, form_values=values):
            await _admin_service(request).publish(
                identity.principal,
                bot_id=bot_id,
                draft_id=draft_id,
                expected_revision=expected_revision,
            )
    except ActionChallengeError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    except BotAdminError as error:
        if error.status_code == 409 and any(item.get("field") == "exit" for item in error.errors):
            # CRY-428: thiếu backtest bản nháp đổi thông số thoát → về trang bot kèm hướng dẫn.
            return Response(
                status_code=303,
                headers={
                    "Location": f"/admin/bots/{bot_id}?draft_validation=exit_backtest_required"
                },
            )
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    return Response(status_code=303, headers={"Location": f"/admin/bots/{bot_id}"})


@router.post(
    "/bots/{bot_id}/pause",
    dependencies=[
        bot_scoped_route(
            BotPermission.RUNTIME_PAUSE,
            csrf=CsrfMode.FORM,
            enforcement=EnforcementMode.SERVICE_AUDITED,
        )
    ],
)
async def pause_bot_form(
    bot_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    reason = values.get("reason", "").strip()
    if not 1 <= len(reason) <= 500:
        raise HTTPException(status_code=422, detail="Lý do cần từ 1 đến 500 ký tự.")
    try:
        await _operations(request, identity).pause_bot(bot_id, reason)
    except BotRuntimeControlError as error:
        raise _control_error(error) from error
    return Response(status_code=303, headers={"Location": f"/admin/bots/{bot_id}"})


@router.post(
    "/bots/{bot_id}/resume",
    dependencies=[
        bot_scoped_route(
            BotPermission.RUNTIME_RESUME,
            csrf=CsrfMode.FORM,
            enforcement=EnforcementMode.SERVICE_AUDITED,
        )
    ],
)
async def resume_bot_form(
    bot_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    reason = values.get("reason", "").strip()
    try:
        expected_revision = int(values.get("expected_revision", ""))
    except ValueError as error:
        raise HTTPException(status_code=422, detail="Cần revision trạng thái hiện hành.") from error
    if not 1 <= len(reason) <= 500 or expected_revision < 1:
        raise HTTPException(status_code=422, detail="Lý do hoặc revision không hợp lệ.")
    try:
        with http_step_up_scope(request, form_values=values):
            await _operations(request, identity).resume_bot(bot_id, reason, expected_revision)
    except ActionChallengeError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    except BotRuntimeControlError as error:
        raise _control_error(error) from error
    return Response(status_code=303, headers={"Location": f"/admin/bots/{bot_id}"})


@router.post("/bots/{bot_id}/disable", dependencies=[owner_route(csrf=CsrfMode.FORM)])
async def disable_bot_form(
    bot_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    reason = values.get("reason", "").strip()
    if not 1 <= len(reason) <= 500:
        raise HTTPException(status_code=422, detail="Lý do cần từ 1 đến 500 ký tự.")
    try:
        await _operations(request, identity).disable_bot(bot_id, reason)
    except (BotRuntimeControlError, BotNotFlatError) as error:
        if isinstance(error, BotRuntimeControlError):
            raise _control_error(error) from error
        raise HTTPException(status_code=409, detail="Bot chưa phẳng để disable.") from error
    return Response(status_code=303, headers={"Location": f"/admin/bots/{bot_id}"})


@router.post("/bots/{bot_id}/enable", dependencies=[owner_route(csrf=CsrfMode.FORM)])
async def enable_bot_form(
    bot_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    reason = values.get("reason", "").strip()
    if not 1 <= len(reason) <= 500:
        raise HTTPException(status_code=422, detail="Lý do cần từ 1 đến 500 ký tự.")
    raw_approval_id = (values.get("approval_id") or "").strip()
    approval_id: UUID | None = None
    if raw_approval_id:
        try:
            approval_id = UUID(raw_approval_id)
        except ValueError as error:
            raise HTTPException(status_code=422, detail="Mã phê duyệt không hợp lệ.") from error
    try:
        with http_step_up_scope(request, form_values=values):
            await _operations(request, identity).enable_bot(bot_id, reason, approval_id=approval_id)
    except ApprovalError as error:
        raise AdminHTTPException(
            error.status_code, error.message, reason_code=error.code
        ) from error
    except ActionChallengeError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    except BotRuntimeControlError as error:
        raise _control_error(error) from error
    return Response(status_code=303, headers={"Location": f"/admin/bots/{bot_id}"})


@router.post(
    "/workspace/kill",
    dependencies=[permission_route(Permission.WORKSPACE_KILL, csrf=CsrfMode.FORM)],
)
async def kill_workspace_form(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    reason = values.get("reason", "").strip()
    if not 1 <= len(reason) <= 500:
        raise HTTPException(status_code=422, detail="Lý do cần từ 1 đến 500 ký tự.")
    try:
        await _operations(request, identity).kill_workspace(reason)
    except BotRuntimeControlError as error:
        raise _control_error(error) from error
    return Response(status_code=303, headers={"Location": "/admin"})


@router.post(
    "/workspace/release",
    dependencies=[permission_route(Permission.WORKSPACE_KILL, csrf=CsrfMode.FORM)],
)
async def release_workspace_form(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    reason = values.get("reason", "").strip()
    try:
        expected_revision = int(values.get("expected_revision", ""))
    except ValueError as error:
        raise HTTPException(status_code=422, detail="Cần revision workspace hiện hành.") from error
    if not 1 <= len(reason) <= 500 or expected_revision < 1:
        raise HTTPException(status_code=422, detail="Lý do hoặc revision không hợp lệ.")
    try:
        with http_step_up_scope(request, form_values=values):
            await _operations(request, identity).release_workspace(reason, expected_revision)
    except ActionChallengeError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    except BotRuntimeControlError as error:
        raise _control_error(error) from error
    return Response(status_code=303, headers={"Location": "/admin"})


@router.get(
    "/flatten",
    dependencies=[owner_route(denied_detail="Chỉ owner được flatten workspace.")],
)
async def flatten_page(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Hiển thị form preview PAPER; service sẽ xác minh owner và MFA gần đây."""
    try:
        csrf_token = await _auth_service(request).issue_csrf_token(read_session_cookie(request))
    except AuthenticationFailure as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    templates = _templates(request)
    return templates.TemplateResponse(
        request=request,
        name="admin/flatten.html",
        context={"identity": identity, "csrf_token": csrf_token},
        headers={"Cache-Control": "no-store"},
    )


@router.post(
    "/flatten/preview",
    dependencies=[
        owner_route(csrf=CsrfMode.FORM, denied_detail="Chỉ owner được flatten workspace.")
    ],
)
async def flatten_preview_form(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    reason = values.get("reason", "").strip()
    try:
        preview = (
            await _flatten_service(request).for_principal(identity.principal).create_preview(reason)
        )
        csrf_token = await _auth_service(request).issue_csrf_token(read_session_cookie(request))
    except FlattenAllError as error:
        status = (
            403
            if error.reason_code in {"CONTROL_PERMISSION_DENIED", "RECENT_MFA_REQUIRED"}
            else 503
        )
        raise HTTPException(
            status_code=status, detail="Không thể tạo preview flatten-all."
        ) from error
    except AuthenticationFailure as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    templates = _templates(request)
    return templates.TemplateResponse(
        request=request,
        name="admin/flatten_preview.html",
        context={
            "identity": identity,
            "preview": preview,
            "reason": reason,
            "idempotency_key": uuid4().hex,
            "csrf_token": csrf_token,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post(
    "/flatten/confirm",
    dependencies=[
        owner_route(csrf=CsrfMode.FORM, denied_detail="Chỉ owner được flatten workspace.")
    ],
)
async def flatten_confirm_form(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    try:
        raw_approval_id = (values.get("approval_id") or "").strip()
        kwargs = {"approval_id": UUID(raw_approval_id)} if raw_approval_id else {}
        with http_step_up_scope(request, form_values=values):
            result = (
                await _flatten_service(request)
                .for_principal(identity.principal)
                .confirm(
                    preview_id=UUID(values.get("preview_id", "")),
                    preview_hash=values.get("preview_hash", ""),
                    idempotency_key=values.get("idempotency_key", ""),
                    reason=values.get("reason", ""),
                    **kwargs,
                )
            )
    except ApprovalError as error:
        raise AdminHTTPException(
            error.status_code, error.message, reason_code=error.code
        ) from error
    except ActionChallengeError as error:
        raise AdminHTTPException(
            error.status_code, error.message, reason_code=error.code
        ) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail="Preview flatten-all không hợp lệ.") from error
    except FlattenAllError as error:
        if error.reason_code == "STEP_UP_SERVICE_UNAVAILABLE":
            status = 503
        elif error.reason_code.startswith("STEP_UP_"):
            status = 403
        else:
            status = {
                "CONTROL_PERMISSION_DENIED": 403,
                "RECENT_MFA_REQUIRED": 403,
                "FLATTEN_PREVIEW_STALE": 409,
                "FLATTEN_PREVIEW_EXPIRED": 409,
                "FLATTEN_IDEMPOTENCY_KEY_REUSED": 409,
            }.get(error.reason_code, 422)
        raise AdminHTTPException(
            status, "Xác nhận flatten-all bị từ chối.", reason_code=error.reason_code
        ) from error
    location = f"/admin/flatten/operations/{result.operation_id}"
    if result.pause_failures:
        # Chỉ truyền số lượng (không ID bot) để trang operation cảnh báo bot chưa tạm dừng.
        location += f"?pause_failed={len(result.pause_failures)}"
    return Response(status_code=303, headers={"Location": location})


@router.get(
    "/flatten/operations/{operation_id}",
    dependencies=[owner_route(denied_detail="Chỉ owner được xem operation flatten.")],
)
async def flatten_operation_page(
    operation_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    pause_failed: Annotated[int, Query(ge=0, le=1000)] = 0,
) -> Response:
    try:
        operation = (
            await _flatten_service(request)
            .for_principal(identity.principal)
            .get_operation(operation_id)
        )
    except FlattenAllError as error:
        status = 404 if error.reason_code == "FLATTEN_OPERATION_NOT_FOUND" else 503
        raise HTTPException(
            status_code=status, detail="Không tìm thấy operation flatten."
        ) from error
    templates = _templates(request)
    return templates.TemplateResponse(
        request=request,
        name="admin/flatten_operation.html",
        context={"identity": identity, "operation": operation, "pause_failed": pause_failed},
        headers={"Cache-Control": "no-store"},
    )


@router.get(
    "/telegram",
    dependencies=[owner_route(denied_detail="Không đủ quyền quản lý Telegram.")],
)
async def telegram_bindings_page(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    flash: str | None = None,
) -> Response:
    """Liệt kê binding đã xác minh, không đọc hoặc hiển thị Telegram user ID."""
    try:
        bindings = await _telegram_binding_service(request).list_bindings(identity.principal)
        csrf_token = await _auth_service(request).issue_csrf_token(read_session_cookie(request))
    except ValueError as error:
        raise HTTPException(status_code=403, detail="Không đủ quyền quản lý Telegram.") from error
    except AuthenticationFailure as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    templates = _templates(request)
    return templates.TemplateResponse(
        request=request,
        name="admin/telegram_bindings.html",
        context={
            "identity": identity,
            "bindings": bindings,
            "csrf_token": csrf_token,
            "telegram_revoked": flash == "telegram-revoked",
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post(
    "/telegram/link",
    dependencies=[
        owner_route(csrf=CsrfMode.FORM, denied_detail="Không đủ quyền quản lý Telegram.")
    ],
)
async def telegram_link_form(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    try:
        with http_step_up_scope(request, form_values=values):
            link = await _telegram_binding_service(request).create_link(
                identity.principal, reason=values.get("reason", "")
            )
        csrf_token = await _auth_service(request).issue_csrf_token(read_session_cookie(request))
    except ActionChallengeError as error:
        if error.code in SAFE_ERROR_REASONS:
            raise AdminHTTPException(
                error.status_code,
                "Không thể tạo mã liên kết Telegram.",
                reason_code=error.code,
            ) from error
        raise HTTPException(
            status_code=error.status_code,
            detail="Không thể tạo mã liên kết Telegram.",
        ) from error
    except TelegramStepUpError as error:
        if error.code in SAFE_ERROR_REASONS:
            raise AdminHTTPException(
                error.status_code,
                "Không thể tạo mã liên kết Telegram.",
                reason_code=error.code,
            ) from error
        raise HTTPException(
            status_code=error.status_code,
            detail="Không thể tạo mã liên kết Telegram.",
        ) from error
    except ValueError as error:
        status = 403 if "owner" in str(error).lower() or "mfa" in str(error).lower() else 422
        raise HTTPException(
            status_code=status, detail="Không thể tạo mã liên kết Telegram."
        ) from error
    except AuthenticationFailure as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    templates = _templates(request)
    return templates.TemplateResponse(
        request=request,
        name="admin/telegram_link_created.html",
        context={
            "identity": identity,
            "link_url": link.url,
            "expires_at": link.expires_at,
            "csrf_token": csrf_token,
        },
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@router.post(
    "/telegram/revoke/{membership_id}",
    dependencies=[
        owner_route(csrf=CsrfMode.FORM, denied_detail="Không đủ quyền quản lý Telegram.")
    ],
)
async def telegram_revoke_form(
    membership_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    try:
        with http_step_up_scope(request, form_values=values):
            await _telegram_binding_service(request).revoke(
                identity.principal, membership_id, reason=values.get("reason", "")
            )
    except ActionChallengeError as error:
        if error.code in SAFE_ERROR_REASONS:
            raise AdminHTTPException(
                error.status_code,
                "Không thể thu hồi liên kết Telegram.",
                reason_code=error.code,
            ) from error
        raise HTTPException(
            status_code=error.status_code,
            detail="Không thể thu hồi liên kết Telegram.",
        ) from error
    except TelegramStepUpError as error:
        if error.code in SAFE_ERROR_REASONS:
            raise AdminHTTPException(
                error.status_code,
                "Không thể thu hồi liên kết Telegram.",
                reason_code=error.code,
            ) from error
        raise HTTPException(
            status_code=error.status_code,
            detail="Không thể thu hồi liên kết Telegram.",
        ) from error
    except ValueError as error:
        status = 403 if "owner" in str(error).lower() or "mfa" in str(error).lower() else 422
        raise HTTPException(
            status_code=status, detail="Không thể thu hồi liên kết Telegram."
        ) from error
    return Response(
        status_code=303,
        headers={"Location": "/admin/telegram?flash=telegram-revoked"},
    )


_TOPIC_SETUP_FAILED = (
    "Telegram không tạo được topic. Hãy bật chế độ topic (Threaded Mode) cho bot trong "
    "@BotFather rồi thử lại; tin vẫn đi vào chat chính như trước."
)


@router.post(
    "/telegram/topics/{membership_id}",
    dependencies=[
        owner_route(csrf=CsrfMode.FORM, denied_detail="Không đủ quyền quản lý Telegram.")
    ],
)
async def telegram_topics_form(
    membership_id: UUID,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """TG-4: tạo topic "Tín hiệu" và "PAPER report" trong chat riêng của binding."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    service = _telegram_binding_service(request)
    try:
        if values.get("action") == "clear":
            await service.clear_topics(identity.principal, membership_id)
        else:
            await service.create_topics(identity.principal, membership_id)
    except TelegramTopicSetupError as error:
        raise HTTPException(status_code=502, detail=_TOPIC_SETUP_FAILED) from error
    except ValueError as error:
        status = 403 if "owner" in str(error).lower() or "mfa" in str(error).lower() else 422
        raise HTTPException(
            status_code=status, detail="Không thể cấu hình topic Telegram."
        ) from error
    return Response(status_code=303, headers={"Location": "/admin/telegram"})


def _parse_optional_iso_datetime(raw: str | None, *, field_name: str) -> datetime | None:
    """Phân tích chuỗi thời gian ISO-8601 có múi giờ; chuỗi rỗng trả về None."""
    if raw is None or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip())
    except ValueError as error:
        raise HTTPException(
            status_code=422, detail=f"{field_name} phải là thời điểm ISO-8601 hợp lệ."
        ) from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise HTTPException(
            status_code=422, detail=f"{field_name} phải bao gồm múi giờ (ví dụ +07:00 hoặc Z)."
        )
    return parsed


@router.get(
    "/reports",
    dependencies=[
        permission_route(
            Permission.WORKSPACE_READ,
            bot_scope=BotScopePolicy(
                BotPermission.REPORT_READ, param_name="bot_id", param_location="query"
            ),
        )
    ],
)
async def reports(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    start: str | None = None,
    end: str | None = None,
    scope: str | None = None,
    bot_id: str | None = None,
    chart_trade_id: str | None = None,
    chart_timeframe: str = "1h",
    symbol: str | None = None,
    side: str | None = None,
    timeframe: str | None = None,
    strategy: str | None = None,
    session_name: str | None = None,
    weekday: str | None = None,
    compare_start: str | None = None,
    compare_end: str | None = None,
) -> Response:
    """Báo cáo bot mặc định; chỉ tổng hợp workspace khi người dùng chọn scope rõ ràng."""
    response.headers["Cache-Control"] = "no-store"
    report: dict[str, Any] | None = None
    report_error: str | None = None
    chart_data: dict[str, Any] | None = None
    parsed_start = _parse_optional_iso_datetime(start, field_name="start")
    parsed_end = _parse_optional_iso_datetime(end, field_name="end")
    parsed_compare_start = _parse_optional_iso_datetime(compare_start, field_name="compare_start")
    parsed_compare_end = _parse_optional_iso_datetime(compare_end, field_name="compare_end")
    parsed_bot_id: UUID | None = None
    parsed_chart_trade_id: UUID | None = None
    if bot_id and bot_id.strip():
        try:
            parsed_bot_id = UUID(bot_id)
        except ValueError as error:
            raise HTTPException(status_code=422, detail="bot_id phải là UUID hợp lệ.") from error
    if chart_trade_id and chart_trade_id.strip():
        try:
            parsed_chart_trade_id = UUID(chart_trade_id)
        except ValueError as error:
            raise HTTPException(
                status_code=422, detail="chart_trade_id phải là UUID hợp lệ."
            ) from error
    if (
        any(value is not None for value in (parsed_start, parsed_end, scope))
        or parsed_bot_id is not None
        or parsed_chart_trade_id is not None
    ):
        if parsed_start is None or parsed_end is None or not (scope and scope.strip()):
            raise HTTPException(
                status_code=422, detail="Cần chọn scope, thời điểm bắt đầu và kết thúc."
            )
        try:
            report_scope = ReportScope(scope.strip())
        except ValueError as error:
            raise HTTPException(
                status_code=422, detail="scope chỉ nhận bot hoặc workspace."
            ) from error
        if report_scope is ReportScope.BOT and parsed_bot_id is None:
            report_error = (
                "Vui lòng chọn một bot cụ thể hoặc chuyển phạm vi sang "
                "Toàn không gian làm việc trước khi phân tích."
            )
        else:
            query = BotReportQuery(
                workspace_id=identity.principal.workspace_id,
                bot_id=parsed_bot_id,
                start=parsed_start,
                end=parsed_end,
                scope=report_scope,
            )
            service = _reporting_service(request)
            try:
                if report_scope is ReportScope.WORKSPACE:
                    report = (
                        await service.get_workspace_report(query, identity.principal)
                    ).as_dict()
                else:
                    report = (await service.get_bot_report(query, identity.principal)).as_dict()
            except BotReportError as error:
                raise HTTPException(
                    status_code=error.status_code,
                    detail={"code": error.code, "message": error.message},
                ) from error

            # Phân tích Post-Mortem và rủi ro cho danh sách trades
            if report and "trades" in report and isinstance(report["trades"], list):
                plans = (
                    await _approved_trade_plans(
                        service, query, identity.principal, report["trades"]
                    )
                    if report_scope is ReportScope.BOT
                    else {}
                )
                for trade in report["trades"]:
                    pm = evaluate_trade_post_mortem(
                        trade, plan=plans.get(str(trade.get("trade_id")))
                    )
                    trade["post_mortem"] = pm.as_dict()

            if parsed_chart_trade_id is not None:
                if report_scope is not ReportScope.BOT or parsed_bot_id is None:
                    raise HTTPException(
                        status_code=422,
                        detail="Biểu đồ trade cần phạm vi một bot được chọn rõ ràng.",
                    )
                try:
                    chart_data = await service.get_trade_chart(
                        query,
                        identity.principal,
                        trade_id=parsed_chart_trade_id,
                        timeframe=chart_timeframe,
                    )
                    if chart_data and "trade" in chart_data:
                        # Kế hoạch đã duyệt là nguồn thật cho SL/TP, đòn bẩy và ngân sách rủi ro.
                        plan = (
                            await _approved_trade_plans(
                                service, query, identity.principal, [chart_data["trade"]]
                            )
                        ).get(str(parsed_chart_trade_id))
                        pm = evaluate_trade_post_mortem(chart_data["trade"], plan=plan)
                        chart_data["trade"]["post_mortem"] = pm.as_dict()
                        chart_data["trade"]["plan"] = plan
                except BotReportError as error:
                    raise HTTPException(
                        status_code=error.status_code,
                        detail={"code": error.code, "message": error.message},
                    ) from error
    try:
        bots = await _admin_service(request).list_bots(identity.principal)
    except BotAdminError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    # Token CSRF chỉ cần cho nút gắn nhãn ca sai lệch; thiếu token thì nút bị máy chủ từ chối.
    try:
        csrf_token = await _auth_service(request).issue_csrf_token(read_session_cookie(request))
    except AuthenticationFailure, HTTPException:
        csrf_token = ""
    templates = _templates(request)
    from trading_bot.domain.portfolio.report_analytics import (
        ReportFilterCriteria,
        breakdown_trades,
        compare_report_periods,
        filter_report_trades,
        filtered_report_hash,
        r_multiples_by_dimensions,
        reconcile_filtered_totals,
    )

    parsed_weekday: int | None = None
    if weekday and weekday.strip():
        try:
            parsed_weekday = int(weekday.strip())
        except ValueError as error:
            raise HTTPException(
                status_code=422, detail="weekday phải trong khoảng 0..6."
            ) from error
        if not 0 <= parsed_weekday <= 6:
            raise HTTPException(status_code=422, detail="weekday phải trong khoảng 0..6.")

    criteria = ReportFilterCriteria(
        symbol=symbol,
        side=side,
        timeframe=timeframe,
        strategy=strategy,
        session_name=session_name,
        weekday=parsed_weekday,
    )
    filtered_trades: list[dict[str, Any]] = []
    breakdown: dict[str, list[dict[str, Any]]] | None = None
    r_by_dimensions: dict[str, Any] | None = None
    filtered_totals: dict[str, Any] | None = None
    filtered_hash: str | None = None
    period_comparison: dict[str, Any] | None = None

    if report and isinstance(report.get("trades"), list):
        filtered_trades = filter_report_trades(report["trades"], criteria)
        if not criteria.is_empty():
            report["trades"] = filtered_trades
        filtered_totals = reconcile_filtered_totals(filtered_trades)
        breakdown = breakdown_trades(filtered_trades)
        r_by_dimensions = r_multiples_by_dimensions(filtered_trades)
        filtered_hash = filtered_report_hash(
            source_report_hash=report.get("report_hash"),
            criteria=criteria,
            filtered_totals=filtered_totals,
            trade_ids=[str(t.get("trade_id", "")) for t in filtered_trades],
        )

        if (parsed_compare_start is None) != (parsed_compare_end is None):
            raise HTTPException(
                status_code=422,
                detail="Cần nhập đủ cả thời điểm bắt đầu và kết thúc của khoảng đối chiếu.",
            )
        if (
            parsed_compare_start is not None
            and parsed_compare_end is not None
            and parsed_start is not None
            and parsed_end is not None
        ):
            cmp_query = BotReportQuery(
                workspace_id=identity.principal.workspace_id,
                bot_id=parsed_bot_id,
                start=parsed_compare_start,
                end=parsed_compare_end,
                scope=ReportScope((scope or "bot").strip()),
            )
            cmp_service = _reporting_service(request)
            try:
                if cmp_query.scope is ReportScope.WORKSPACE:
                    cmp_raw = (
                        await cmp_service.get_workspace_report(cmp_query, identity.principal)
                    ).as_dict()
                else:
                    cmp_raw = (
                        await cmp_service.get_bot_report(cmp_query, identity.principal)
                    ).as_dict()
            except BotReportError as error:
                raise HTTPException(
                    status_code=error.status_code,
                    detail={"code": error.code, "message": error.message},
                ) from error
            cmp_trades = filter_report_trades(cmp_raw.get("trades", []), criteria)
            period_comparison = compare_report_periods(filtered_trades, cmp_trades)

    journal_attribution: dict[str, Any] | None = None
    selected_journal: dict[str, Any] | None = None
    mtm_analytics: dict[str, Any] | None = None
    if report is not None and parsed_start is not None and parsed_end is not None:
        mtm_query = BotReportQuery(
            workspace_id=identity.principal.workspace_id,
            bot_id=parsed_bot_id,
            start=parsed_start,
            end=parsed_end,
            scope=ReportScope((scope or "bot").strip()),
        )
        rep_service = _reporting_service(request)
        mtm_fn = getattr(rep_service, "get_report_mfe_mae_mtm_benchmark", None)
        if callable(mtm_fn):
            raw_mtm = mtm_fn(
                mtm_query,
                identity.principal,
                trades=filtered_trades,
            )
            if inspect.isawaitable(raw_mtm):
                raw_mtm = await raw_mtm
            if isinstance(raw_mtm, dict) and "excursion_summary" in raw_mtm:
                mtm_analytics = raw_mtm
                ex_map = mtm_analytics.get("trade_excursions", {})
                for trade in filtered_trades:
                    if isinstance(trade, dict):
                        ex = ex_map.get(str(trade.get("trade_id", "")))
                        if ex is not None:
                            trade["excursion"] = ex
                            trade["mfe_pct"] = ex.get("mfe_pct")
                            trade["mae_pct"] = ex.get("mae_pct")

    journal_service = getattr(request.app.state, "trade_journal_service", None)
    if report is not None and journal_service is not None:
        try:
            journal_attribution = await journal_service.build_attribution_summary(
                identity.principal,
                trades=filtered_trades,
                bot_id=parsed_bot_id,
            )
            if parsed_chart_trade_id is not None:
                selected_journal = await journal_service.get_trade_journal(
                    identity.principal,
                    trade_id=parsed_chart_trade_id,
                    bot_id=parsed_bot_id,
                )
        except TradeJournalError:
            journal_attribution = None

    selection = {
        "scope": (scope or "bot").strip() or "bot",
        "bot_id": str(parsed_bot_id or ""),
    }
    window_params = {
        "start": parsed_start.isoformat() if parsed_start is not None else "",
        "end": parsed_end.isoformat() if parsed_end is not None else "",
    }
    comparison_params = {
        "compare_start": parsed_compare_start.isoformat()
        if parsed_compare_start is not None
        else "",
        "compare_end": parsed_compare_end.isoformat() if parsed_compare_end is not None else "",
    }
    filters = criteria.as_dict()
    trade_params = window_params | {
        name: value for name, value in filters.items() if value is not None
    }
    export_params = {name: value for name, value in selection.items() if value} | trade_params
    navigation_params = trade_params | {
        name: value for name, value in comparison_params.items() if value
    }
    return templates.TemplateResponse(
        request=request,
        name="admin/reports.html",
        context={
            "identity": identity,
            "csrf_token": csrf_token,
            "bots": [_bot_view(bot) for bot in bots],
            "report": report,
            "report_error": report_error,
            "chart_data": chart_data,
            "chart_timeframe": chart_timeframe,
            **selection,
            **window_params,
            **comparison_params,
            "filters": filters,
            "navigation_params": navigation_params,
            "export_url": f"/admin/reports/export.csv?{urlencode(export_params)}",
            "breakdown": breakdown,
            "r_by_dimensions": r_by_dimensions,
            "mtm_analytics": mtm_analytics,
            "filtered_totals": filtered_totals,
            "filtered_hash": filtered_hash,
            "period_comparison": period_comparison,
            "journal_attribution": journal_attribution,
            "selected_journal": selected_journal,
        },
        headers={"Cache-Control": "no-store"},
    )


# Cửa sổ mặc định khi client không gửi thời điểm đóng: khớp trang chi tiết bot (30 ngày).
RETRAINING_LABEL_DEFAULT_WINDOW = timedelta(days=30)


async def _ledger_trade_for_label(
    request: Request,
    principal: Principal,
    bot_id: UUID,
    trade_id: UUID,
    closed_at_hint: object,
) -> dict[str, Any]:
    """Tìm giao dịch đã đóng trong báo cáo ledger của bot; 404 nếu không có trong ledger."""
    end = datetime.now(UTC)
    start = end - RETRAINING_LABEL_DEFAULT_WINDOW
    if isinstance(closed_at_hint, str) and closed_at_hint:
        try:
            closed_at = datetime.fromisoformat(closed_at_hint)
        except ValueError as error:
            raise HTTPException(status_code=422, detail="closed_at không hợp lệ.") from error
        if closed_at.tzinfo is None:
            raise HTTPException(status_code=422, detail="closed_at phải có múi giờ.")
        # Báo cáo lọc theo giờ đóng trong [start, end): cửa sổ hẹp quanh gợi ý của client.
        start, end = closed_at - timedelta(seconds=1), closed_at + timedelta(seconds=1)
    try:
        report = await _reporting_service(request).get_bot_report(
            BotReportQuery(
                workspace_id=principal.workspace_id,
                bot_id=bot_id,
                start=start,
                end=end,
                scope=ReportScope.BOT,
            ),
            principal,
        )
    except BotReportError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    trades = report.as_dict().get("trades", [])
    trade = next(
        (row for row in trades if isinstance(row, dict) and row.get("trade_id") == str(trade_id)),
        None,
    )
    if trade is None:
        raise HTTPException(
            status_code=404, detail="Không tìm thấy giao dịch đã đóng trong ledger."
        )
    return trade


def _holding_duration_seconds(trade: dict[str, Any]) -> int | None:
    try:
        opened = datetime.fromisoformat(str(trade["opened_at"]))
        closed = datetime.fromisoformat(str(trade["closed_at"]))
    except KeyError, ValueError:
        return None
    return max(0, int((closed - opened).total_seconds()))


@router.post(
    "/api/trades/{trade_id}/ingest-negative-sample",
    dependencies=[
        roles_route(
            *RETRAINING_LABEL_ROLES,
            csrf=CsrfMode.HEADER,
            denied_detail="Vai trò hiện tại không được gắn nhãn ca.",
        )
    ],
)
async def ingest_trade_negative_sample(
    request: Request,
    response: Response,
    trade_id: UUID,
    identity: Annotated[AuthIdentity, Depends(require_csrf)],
    reason: str | None = None,
) -> dict[str, Any]:
    """Gắn nhãn một ca giao dịch sai lệch/thua lỗ để rà soát cho huấn luyện lại.

    Thao tác đổi trạng thái nên bắt buộc CSRF và vai trò được phép rà soát. Dữ liệu ca lấy từ
    ledger PAPER theo `trade_id` (không tin dữ liệu client). Bản ghi hiện chỉ nằm trong bộ nhớ
    tiến trình; chưa nối vào dataset WP06 và mất khi khởi động lại.
    """
    response.headers["Cache-Control"] = "no-store"
    if not identity.principal.roles & RETRAINING_LABEL_ROLES:
        raise HTTPException(status_code=403, detail="Vai trò hiện tại không được gắn nhãn ca.")
    service = _learning_post_mortem_service(request)
    body: dict[str, Any] = {}
    try:
        parsed_body = await request.json()
    except ValueError:
        parsed_body = {}
    if isinstance(parsed_body, dict):
        body = parsed_body
    try:
        bot_id = UUID(str(body.get("bot_id")))
    except ValueError as error:
        raise HTTPException(status_code=422, detail="Thiếu mã bot hợp lệ của giao dịch.") from error
    override_reason = reason or body.get("reason")
    # Dữ liệu ca (hướng lệnh, PnL, chi phí, fill, lý do) đọc từ ledger PAPER, không lấy từ client:
    # client chỉ gửi mã bot, lý do và gợi ý thời điểm đóng để chọn cửa sổ báo cáo.
    ledger_trade = await _ledger_trade_for_label(
        request, identity.principal, bot_id, trade_id, body.get("closed_at")
    )
    trade_payload: dict[str, Any] = {"trade_id": str(trade_id), "bot_id": str(bot_id)}
    for key in RETRAINING_LABEL_TRADE_FIELDS:
        if ledger_trade.get(key) is not None:
            trade_payload[key] = ledger_trade[key]
    holding = _holding_duration_seconds(ledger_trade)
    if holding is not None:
        trade_payload["holding_duration_seconds"] = holding
    session_factory = getattr(request.app.state, "session_factory", None) or getattr(
        request.app.state, "database_session_factory", None
    )
    persisted = False
    try:
        if session_factory is not None:
            from trading_bot.application.outbox import UnitOfWork

            async with UnitOfWork(
                session_factory,
                workspace_id=identity.principal.workspace_id,
            ) as unit:
                sample = await service.persist_trade_for_ai_retraining(
                    session=unit.session,
                    workspace_id=identity.principal.workspace_id,
                    trade_dict=trade_payload,
                    override_reason=override_reason,
                    ingested_by=identity.email,
                )
            persisted = True
        else:
            sample = service.ingest_trade_for_ai_retraining(
                trade_payload,
                override_reason=override_reason,
                ingested_by=identity.email,
            )
    except ValueError as error:
        raise HTTPException(
            status_code=422, detail="Thiếu cặp giao dịch hoặc hướng lệnh của ca cần gắn nhãn."
        ) from error
    return {
        "status": "success",
        "persisted": persisted,
        "message": (
            "Đã lưu bền nhãn rà soát hậu kiểm; ca giao dịch sẵn sàng cho quy trình đối soát AI."
            if persisted
            else "Đã tiếp nhận ca sai lệch để rà soát; nhãn chỉ lưu tạm trong phiên chạy."
        ),
        "sample": sample.as_dict(),
    }


@router.post(
    "/api/trades/{trade_id}/queue-ai-retraining",
    dependencies=[
        roles_route(
            *RETRAINING_LABEL_ROLES,
            csrf=CsrfMode.HEADER,
            denied_detail="Vai trò hiện tại không được gắn nhãn ca.",
        )
    ],
)
async def queue_trade_ai_retraining(
    request: Request,
    response: Response,
    trade_id: UUID,
    identity: Annotated[AuthIdentity, Depends(require_csrf)],
    reason: str | None = None,
) -> dict[str, Any]:
    """Gắn nhãn và đưa ca giao dịch sai lệch vào hàng đợi huấn luyện lại AI (alias)."""
    return await ingest_trade_negative_sample(
        request=request,
        response=response,
        trade_id=trade_id,
        identity=identity,
        reason=reason,
    )


_RELEASE_NOTICE_MESSAGES: dict[str, str] = {
    "published": "Đã công bố bản phát hành chiến lược trong không gian làm việc.",
    "retired": "Đã thu hồi bản phát hành chiến lược khỏi trạng thái hoạt động.",
}


async def _issue_optional_csrf_token(request: Request) -> str:
    try:
        return await _auth_service(request).issue_csrf_token(read_session_cookie(request))
    except AuthenticationFailure, HTTPException:
        return ""


async def _render_strategy_cards_page(
    request: Request,
    identity: AuthIdentity,
    *,
    status_code: int = 200,
    active_tab: str = "tab-cards",
    release_notice: str | None = None,
    release_error: str | None = None,
) -> Response:
    card_service = _strategy_card_service(request)
    release_service = _strategy_release_service(request)
    cards = await card_service.list_strategy_cards(identity.principal)
    try:
        releases = await release_service.list_releases(identity.principal)
    except StrategyReleaseAdminError:
        releases = []
    csrf_token = await _issue_optional_csrf_token(request)
    templates = _templates(request)
    return templates.TemplateResponse(
        request=request,
        name="admin/strategy_cards.html",
        context={
            "identity": identity,
            "cards": cards,
            "total_cards": len(cards),
            "active_cards_count": sum(1 for c in cards if c.is_active),
            "verified_cards_count": sum(
                1 for c in cards if c.is_verified and c.consensus_status == "ok"
            ),
            "releases": releases,
            "published_releases_count": sum(1 for r in releases if r.is_published),
            "retired_releases_count": sum(1 for r in releases if r.is_retired),
            "unpublished_releases_count": sum(
                1 for r in releases if r.workspace_status in {"UNPUBLISHED", "HASH_MISMATCH"}
            ),
            "can_manage_releases": Role.OWNER in identity.principal.roles,
            "csrf_token": csrf_token,
            "active_tab": active_tab,
            "release_notice": release_notice,
            "release_error": release_error,
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/strategy-cards", dependencies=[permission_route(Permission.WORKSPACE_READ)])
async def strategy_cards_page(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    release_status: str | None = None,
    release_id: str | None = None,
) -> Response:
    """Hiển thị danh sách Strategy Cards, các tầng L0-L6, kiểm định và Quản lý Phát hành."""
    response.headers["Cache-Control"] = "no-store"
    notice: str | None = None
    active_tab = "tab-cards"
    if release_status in _RELEASE_NOTICE_MESSAGES:
        active_tab = "tab-releases"
        prefix = _RELEASE_NOTICE_MESSAGES[release_status]
        safe_id = (release_id or "").strip()
        notice = f"{prefix} ({safe_id})" if safe_id else prefix
    return await _render_strategy_cards_page(
        request,
        identity,
        active_tab=active_tab,
        release_notice=notice,
    )


@router.post(
    "/strategy-releases/publish",
    dependencies=[owner_route(csrf=CsrfMode.FORM)],
)
async def publish_strategy_release_form(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Owner công bố một `strategy_release` từ catalog vào workspace (MFA + lý do + audit)."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    release_id = values.get("release_id", "").strip()
    reason = values.get("reason", "")
    expected_hash = values["content_hash"] if "content_hash" in values else None
    raw_approval_id = (values.get("approval_id") or "").strip()
    parsed_approval_id = UUID(raw_approval_id) if raw_approval_id else None
    env_mode = (values.get("environment") or "PAPER").strip().upper() or "PAPER"
    try:
        with http_step_up_scope(request, form_values=values):
            updated = await _strategy_release_service(request).publish_release(
                identity.principal,
                release_id=release_id,
                reason=reason,
                expected_content_hash=expected_hash,
                approval_id=parsed_approval_id,
                environment=env_mode,
            )
    except ActionChallengeError as error:
        return await _render_strategy_cards_page(
            request,
            identity,
            status_code=error.status_code,
            active_tab="tab-releases",
            release_error=error.message,
        )
    except StrategyReleaseAdminError as error:
        return await _render_strategy_cards_page(
            request,
            identity,
            status_code=error.status_code,
            active_tab="tab-releases",
            release_error=error.message,
        )
    query = urlencode({"release_status": "published", "release_id": updated.release_id})
    return Response(
        status_code=303,
        headers={
            "Location": f"/admin/strategy-cards?{query}#tab-releases",
            "Cache-Control": "no-store",
        },
    )


@router.post(
    "/strategy-releases/retire",
    dependencies=[owner_route(csrf=CsrfMode.FORM)],
)
async def retire_strategy_release_form(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Owner thu hồi một `strategy_release` khỏi workspace (MFA + lý do + audit)."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    release_id = values.get("release_id", "").strip()
    reason = values.get("reason", "")
    expected_hash = values["content_hash"] if "content_hash" in values else None
    raw_approval_id = (values.get("approval_id") or "").strip()
    parsed_approval_id = UUID(raw_approval_id) if raw_approval_id else None
    env_mode = (values.get("environment") or "PAPER").strip().upper() or "PAPER"
    try:
        with http_step_up_scope(request, form_values=values):
            updated = await _strategy_release_service(request).retire_release(
                identity.principal,
                release_id=release_id,
                reason=reason,
                expected_content_hash=expected_hash,
                approval_id=parsed_approval_id,
                environment=env_mode,
            )
    except ActionChallengeError as error:
        return await _render_strategy_cards_page(
            request,
            identity,
            status_code=error.status_code,
            active_tab="tab-releases",
            release_error=error.message,
        )
    except StrategyReleaseAdminError as error:
        return await _render_strategy_cards_page(
            request,
            identity,
            status_code=error.status_code,
            active_tab="tab-releases",
            release_error=error.message,
        )
    query = urlencode({"release_status": "retired", "release_id": updated.release_id})
    return Response(
        status_code=303,
        headers={
            "Location": f"/admin/strategy-cards?{query}#tab-releases",
            "Cache-Control": "no-store",
        },
    )


MARKET_CHART_DEFAULT_TIMEFRAME = "5m"
_CHART_SYMBOL_PATTERN = re.compile(r"[A-Z0-9_]{2,32}")


def _chart_symbol(value: str | None) -> str | None:
    """Symbol hợp lệ theo quy ước cấu hình (chữ hoa/số/gạch dưới) hoặc ``None``."""
    if value is None or not value.strip():
        return None
    symbol = value.strip().upper()
    if not _CHART_SYMBOL_PATTERN.fullmatch(symbol):
        raise HTTPException(status_code=422, detail="Mã giao dịch (symbol) không hợp lệ.")
    return symbol


def _report_http_error(error: BotReportError) -> HTTPException:
    return HTTPException(
        status_code=error.status_code,
        detail={"code": error.code, "message": error.message},
    )


@router.get(
    "/chart",
    dependencies=[
        permission_route(
            Permission.WORKSPACE_READ,
            bot_scope=BotScopePolicy(
                BotPermission.REPORT_READ, param_name="bot_id", param_location="query"
            ),
        )
    ],
)
async def market_chart_page(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    bot_id: str | None = None,
    symbol: str | None = None,
    timeframe: str = MARKET_CHART_DEFAULT_TIMEFRAME,
) -> Response:
    """Chart thị trường kiểu TradingView (SIG-7) từ nến đã lưu; chỉ đọc, không gửi lệnh.

    Quyền xem theo bot đang chọn (``REPORT_READ``); danh sách mã/khung là những gì thực sự
    có nến đã đóng trong kho nội bộ của workspace — không liệt kê mã không có dữ liệu.
    """
    timeframe = (timeframe or "").strip() or MARKET_CHART_DEFAULT_TIMEFRAME
    if timeframe not in MARKET_CHART_INTERVAL_SECONDS:
        raise HTTPException(status_code=422, detail="Khung biểu đồ không được hỗ trợ.")
    requested_symbol = _chart_symbol(symbol)
    parsed_bot_id = None
    if bot_id and bot_id.strip():
        try:
            parsed_bot_id = UUID(bot_id)
        except ValueError as error:
            raise HTTPException(status_code=422, detail="bot_id phải là UUID hợp lệ.") from error
    service = _reporting_service(request)
    try:
        scope = await service.get_market_chart_scope(
            identity.principal, bot_id=parsed_bot_id, symbol=requested_symbol, timeframe=timeframe
        )
    except BotReportError as error:
        raise _report_http_error(error) from error
    selected = None
    if parsed_bot_id is not None:
        selected = next(bot for bot in scope.bots if bot.id == parsed_bot_id)
    elif scope.bots:
        candidates = [bot for bot in scope.bots if bot.status == "ENABLED"] or scope.bots
        selected = next(
            (bot for bot in candidates if scope.open_symbols.get(bot.id)), candidates[0]
        )
    series = scope.series
    available_symbols = [code for code, frames in series.items() if timeframe in frames]
    selected_symbol: str | None = None
    payload: dict[str, Any] | None = None
    signal_view: dict[str, Any] | None = None
    overview: dict[str, Any] | None = None
    setups: list[dict[str, Any]] = []
    insights: dict[str, Any] | None = None
    if selected is not None:
        try:
            if requested_symbol is not None:
                if requested_symbol not in series:
                    raise HTTPException(
                        status_code=404, detail="Chưa có nến đã lưu cho mã giao dịch này."
                    )
                selected_symbol = requested_symbol
            elif available_symbols:
                selected_symbol = next(
                    iter(scope.open_symbols.get(selected.id, ())),
                    available_symbols[0],
                )
            if selected_symbol is not None:
                ob_higher = higher_ob_timeframe(timeframe)
                now_utc = datetime.now(UTC)

                async def _no_higher() -> None:
                    return None

                (
                    bars,
                    higher_bars,
                    signal_view,
                    calendar_events,
                    history_trades,
                    decision_log,
                    macro_h06,
                ) = await asyncio.gather(
                    service.get_market_bars(
                        identity.principal,
                        bot_id=selected.id,
                        symbol=selected_symbol,
                        timeframe=timeframe,
                        limit=MARKET_CHART_DEFAULT_LIMIT,
                    ),
                    service.get_market_bars(
                        identity.principal,
                        bot_id=selected.id,
                        symbol=selected_symbol,
                        timeframe=ob_higher,
                        limit=MARKET_CHART_DEFAULT_LIMIT,
                    )
                    if ob_higher is not None
                    else _no_higher(),
                    service.get_latest_signal(identity.principal, bot_id=selected.id),
                    _calendar_events(request, identity.principal),
                    service.get_trade_history(
                        identity.principal,
                        bot_id=selected.id,
                        symbol=selected_symbol,
                        start=now_utc - STATISTICS_WINDOW,
                        end=now_utc,
                    ),
                    _decision_log_safe(service, identity.principal, bot_id=selected.id, limit=40),
                    _macro_h06_status(service, identity.principal, bot_id=selected.id, now=now_utc),
                )
                # CK-2 mục 3: vai trò khung lấy từ setup/strategy đang ghim, không cứng trong UI.
                strategy_id = ((signal_view or {}).get("card") or {}).get("strategy_id")
                kz_state = _killzone_schedule_service(request).get_for_workspace(
                    identity.principal.workspace_id
                )
                overview_kwargs: dict[str, Any] = {
                    "bot_id": selected.id,
                    "symbol": selected_symbol,
                    "timeframe": timeframe,
                    "mtf_roles": resolve_mtf_roles(strategy_id),
                }
                if kz_state.revision > 0:
                    overview_kwargs["killzone_definitions"] = kz_state.definitions
                payload, overview = await asyncio.gather(
                    asyncio.to_thread(
                        build_market_chart_payload,
                        symbol=selected_symbol,
                        timeframe=timeframe,
                        bars=bars,
                        higher_bars=higher_bars,
                        killzone_definitions=kz_state.definitions,
                        killzone_table_version=kz_state.version,
                    ),
                    service.get_market_overview(identity.principal, **overview_kwargs),
                )
                payload["signal_card"] = _card_for_symbol(signal_view, selected_symbol)
                # CK-6: bảng Entry theo phạm vi đọc báo cáo hiện hành.
                setups = await service.get_setup_board(
                    identity.principal,
                    bots=[(bot.id, bot.name) for bot in scope.bots],
                    bonus=context_conditions(
                        datetime.now(UTC),
                        next_funding_time=_next_funding(overview),
                        calendar_events=calendar_events,
                    ),
                )
                # CK-12: trạng thái vận hành từng bot (chạy song song thay vì N+1 tuần tự).
                if setups:
                    runtimes = await asyncio.gather(
                        *(
                            _runtime_status(request, identity, UUID(item["bot_id"]))
                            for item in setups
                        )
                    )
                    for item, runtime_item in zip(setups, runtimes, strict=True):
                        item["runtime"] = runtime_item
                        item["analysis_link"] = _bot_analysis_links(
                            bot_id=item["bot_id"],
                            symbol=selected_symbol,
                            timeframe=timeframe,
                            strategy_id=item.get("strategy_id"),
                            strategy_release_id=item.get("strategy_release_id"),
                        )
                timeline_signals = list(decision_log.get("decisions") or [])
                if signal_view and signal_view.get("card"):
                    card = signal_view["card"]
                    if card.get("symbol") == selected_symbol and not any(
                        d.get("status") == "CANDIDATE"
                        and d.get("evaluated_at") == card.get("evaluated_at")
                        for d in timeline_signals
                    ):
                        timeline_signals.append(
                            {
                                "evaluated_at": card.get("evaluated_at") or card.get("signal_at"),
                                "status": "CANDIDATE",
                                "direction": card.get("direction"),
                                "symbol": card.get("symbol"),
                                "strategy_release_id": card.get("strategy_release_id"),
                                "reference_price": (card.get("entry_zone") or {}).get("low"),
                                "reason_code": card.get("reason_code"),
                            }
                        )
                timeline = build_chart_timeline(
                    symbol=selected_symbol,
                    signals=timeline_signals,
                    trades=history_trades,
                    open_positions=(overview or {}).get("positions") or (),
                    official_macro_events=macro_h06.get("upcoming") or (),
                    internal_calendar_events=calendar_events or (),
                )
                if payload is not None:
                    payload["timeline_events"] = [
                        event for event in timeline if event["kind"] in ("signal", "paper_fill")
                    ]
                insights = {
                    "narrative": market_narrative(payload or {}, overview),
                    "levels": price_levels(
                        payload or {},
                        current_price=((overview or {}).get("candle") or {}).get("price"),
                    )[:20],
                    "calendar": [
                        event
                        for event in calendar_events or []
                        if datetime.fromisoformat(event["event_at"]) >= now_utc
                    ][:10],
                    "calendar_available": calendar_events is not None,
                    "macro_h06": macro_h06,
                    "timeline": timeline,
                    "statistics": trade_statistics(history_trades),
                }
            else:
                signal_view = await service.get_latest_signal(
                    identity.principal, bot_id=selected.id
                )
        except BotReportError as error:
            raise _report_http_error(error) from error
    return _templates(request).TemplateResponse(
        request=request,
        name="admin/market_chart.html",
        context={
            "identity": identity,
            "csrf_token": await issue_admin_csrf_token(request),
            "bots": scope.bots,
            "selected_bot": selected,
            "series": series,
            "symbol_choices": coin_choices(
                (selected_symbol,) if selected_symbol else (), only=tuple(series)
            ),
            "selected_symbol": selected_symbol,
            "available_timeframes": series.get(selected_symbol or "", []),
            "timeframe": timeframe,
            "timeframes": list(MARKET_CHART_INTERVAL_SECONDS),
            "chart_payload": payload,
            "chart_drawings_enabled": (
                getattr(request.app.state, "chart_drawing_service", None) is not None
                or getattr(request.app.state, "session_factory", None) is not None
            ),
            "signal_view": signal_view,
            "signal_analysis_link": (
                _bot_analysis_links(
                    bot_id=selected.id,
                    symbol=selected_symbol,
                    timeframe=timeframe,
                    strategy_id=((signal_view or {}).get("card") or {}).get("strategy_id"),
                    strategy_release_id=(
                        ((signal_view or {}).get("card") or {}).get("strategy_release_id")
                        or ((signal_view or {}).get("latest_decision") or {}).get(
                            "strategy_release_id"
                        )
                    ),
                )
                if selected is not None
                else None
            ),
            "overview": overview,
            "setups": setups,
            "insights": insights,
            "setup_cards": [
                {"bot_name": item["bot_name"], "label": item["label"], "card": item["card"]}
                for item in setups
                if item.get("card") and item["card"].get("symbol") == selected_symbol
            ],
        },
        headers={"Cache-Control": "no-store"},
    )


STATISTICS_WINDOW = timedelta(days=90)


async def _runtime_status(
    request: Request, identity: AuthIdentity, bot_id: UUID
) -> dict[str, Any] | None:
    """Trạng thái vận hành của bot cho bảng giám sát (CK-12); ``None`` khi không đọc được."""
    service = getattr(request.app.state, "bot_operations_service", None)
    if service is None:
        return None
    try:
        status = await service.for_principal(identity.principal).bot_status(bot_id)
    except Exception:  # noqa: BLE001 - bảng giám sát chỉ đọc, lỗi một bot không làm hỏng trang
        return None
    return dict(status.as_dict())


async def _decision_log_safe(
    service: Any, principal: Principal, *, bot_id: UUID, limit: int = 40
) -> dict[str, Any]:
    """Đọc nhật ký quyết định cho dòng thời gian CK-10; lỗi không làm hỏng trang chart."""
    getter = getattr(service, "get_decision_log", None)
    if getter is None:
        return {"decisions": []}
    try:
        result: dict[str, Any] = await getter(principal, bot_id=bot_id, limit=limit)
    except BotReportError:
        return {"decisions": []}
    return result


async def _macro_h06_status(
    service: Any, principal: Principal, *, bot_id: UUID, now: datetime
) -> dict[str, Any]:
    """Trạng thái ``macro_blackout`` H06 từ lịch chính thức AI-4; thiếu nguồn → ``unknown``."""
    getter = getattr(service, "get_macro_h06_status", None)
    if getter is None:
        return macro_h06_status_view([], now=now)
    try:
        status: dict[str, Any] = await getter(principal, bot_id=bot_id, now=now)
    except BotReportError:
        return macro_h06_status_view([], now=now)
    return status


async def _calendar_events(request: Request, principal: Principal) -> list[dict[str, Any]] | None:
    """Lịch nội bộ ±7 ngày; ``None`` khi dịch vụ lịch chưa sẵn sàng hoặc không đọc được."""
    service = getattr(request.app.state, "economic_calendar_service", None)
    if service is None:
        return None
    try:
        events: list[dict[str, Any]] = await service.around(principal, now=datetime.now(UTC))
    except EconomicCalendarError:
        return None
    return events


def _next_funding(overview: dict[str, Any] | None) -> datetime | None:
    """Mốc funding kế tiếp từ khối mark của overview (CK-1); ``None`` khi chưa có mark."""
    mark = (overview or {}).get("mark") or {}
    raw = mark.get("next_funding_time")
    return datetime.fromisoformat(raw) if raw else None


def _card_for_symbol(
    signal_view: dict[str, Any] | None, symbol: str | None
) -> dict[str, Any] | None:
    """Chỉ vẽ thẻ lên chart khi tín hiệu cùng mã đang xem và còn hiệu lực."""
    card: dict[str, Any] | None = (signal_view or {}).get("card")
    if not card or card.get("symbol") != symbol or card.get("is_expired", True):
        return None
    return card


_CHART_API_POLICY = bot_scoped_route(BotPermission.REPORT_READ, param_location="query")


@router.get("/api/chart", dependencies=[_CHART_API_POLICY])
async def market_chart_api(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    bot_id: UUID,
    symbol: str,
    timeframe: str = MARKET_CHART_DEFAULT_TIMEFRAME,
    limit: Annotated[int, Query(ge=50, le=MARKET_CHART_MAX_LIMIT)] = MARKET_CHART_DEFAULT_LIMIT,
    fp: str | None = None,
) -> dict[str, Any]:
    """JSON chart cho polling 5 giây; ``fp`` trùng thì chỉ trả ``status: unchanged``."""
    response.headers["Cache-Control"] = "no-store"
    timeframe = (timeframe or "").strip() or MARKET_CHART_DEFAULT_TIMEFRAME
    if timeframe not in MARKET_CHART_INTERVAL_SECONDS:
        raise HTTPException(status_code=422, detail="Khung biểu đồ không được hỗ trợ.")
    chart_symbol = _chart_symbol(symbol)
    if chart_symbol is None:
        raise HTTPException(status_code=422, detail="Thiếu mã giao dịch (symbol).")
    try:
        bars = await _reporting_service(request).get_market_bars(
            identity.principal,
            bot_id=bot_id,
            symbol=chart_symbol,
            timeframe=timeframe,
            limit=limit,
        )
        ob_higher = higher_ob_timeframe(timeframe)
        higher_bars = (
            await _reporting_service(request).get_market_bars(
                identity.principal,
                bot_id=bot_id,
                symbol=chart_symbol,
                timeframe=ob_higher,
                limit=limit,
            )
            if ob_higher is not None
            else None
        )
    except BotReportError as error:
        raise _report_http_error(error) from error
    fingerprint = chart_fingerprint_with_higher(
        chart_symbol, timeframe, bars, ob_higher, higher_bars
    )
    if fp is not None and fp == fingerprint:
        return {"status": "unchanged", "fingerprint": fingerprint}
    kz_state = _killzone_schedule_service(request).get_for_workspace(
        identity.principal.workspace_id
    )
    payload = build_market_chart_payload(
        symbol=chart_symbol,
        timeframe=timeframe,
        bars=bars,
        higher_bars=higher_bars,
        killzone_definitions=kz_state.definitions,
        killzone_table_version=kz_state.version,
    )
    try:
        signal_view = await _reporting_service(request).get_latest_signal(
            identity.principal, bot_id=bot_id
        )
    except BotReportError as error:
        raise _report_http_error(error) from error
    payload["signal_card"] = _card_for_symbol(signal_view, chart_symbol)
    return {"status": "ok"} | payload


@router.get("/api/chart/overview", dependencies=[_CHART_API_POLICY])
async def market_overview_api(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    bot_id: UUID,
    symbol: str,
    timeframe: str = MARKET_CHART_DEFAULT_TIMEFRAME,
) -> dict[str, Any]:
    """Dải thông số (CK-1) + ma trận đa khung (CK-2) cho polling ~2 giây; chỉ đọc."""
    response.headers["Cache-Control"] = "no-store"
    timeframe = (timeframe or "").strip() or MARKET_CHART_DEFAULT_TIMEFRAME
    if timeframe not in MARKET_CHART_INTERVAL_SECONDS:
        raise HTTPException(status_code=422, detail="Khung biểu đồ không được hỗ trợ.")
    chart_symbol = _chart_symbol(symbol)
    if chart_symbol is None:
        raise HTTPException(status_code=422, detail="Thiếu mã giao dịch (symbol).")
    try:
        kz_state = _killzone_schedule_service(request).get_for_workspace(
            identity.principal.workspace_id
        )
        overview_kwargs: dict[str, Any] = {
            "bot_id": bot_id,
            "symbol": chart_symbol,
            "timeframe": timeframe,
        }
        if kz_state.revision > 0:
            overview_kwargs["killzone_definitions"] = kz_state.definitions
        overview = await _reporting_service(request).get_market_overview(
            identity.principal, **overview_kwargs
        )
    except BotReportError as error:
        raise _report_http_error(error) from error
    return {"status": "ok"} | overview


def _chart_drawings_service(request: Request) -> Any:
    from trading_bot.application.chart_drawings import ChartDrawingService

    service = getattr(request.app.state, "chart_drawing_service", None)
    if service is not None:
        return service
    sessions = getattr(request.app.state, "session_factory", None)
    if sessions is None:
        raise HTTPException(status_code=503, detail="Dịch vụ lưu bản vẽ chưa sẵn sàng.")
    return ChartDrawingService(sessions)


@router.get(
    "/api/chart/drawings",
    dependencies=[permission_route(Permission.WORKSPACE_READ)],
)
async def get_chart_drawings_api(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    symbol: str,
) -> dict[str, Any]:
    """Lấy danh sách bản vẽ cá nhân của thành viên hiện tại theo mã giao dịch (CRY-226)."""
    response.headers["Cache-Control"] = "no-store"
    try:
        data = await _chart_drawings_service(request).get_drawings(
            identity.principal, symbol=symbol
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"status": "ok"} | data


@router.put(
    "/api/chart/drawings",
    dependencies=[permission_route(Permission.WORKSPACE_READ, csrf=CsrfMode.HEADER)],
)
async def save_chart_drawings_api(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> dict[str, Any]:
    """Lưu danh sách bản vẽ cá nhân vào PostgreSQL dưới RLS workspace + thành viên (CRY-226)."""
    response.headers["Cache-Control"] = "no-store"
    try:
        body = await request.json()
    except Exception as error:
        raise HTTPException(status_code=400, detail="Payload JSON không hợp lệ.") from error
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="Payload phải là đối tượng JSON.")
    symbol = body.get("symbol")
    if not isinstance(symbol, str):
        raise HTTPException(status_code=422, detail="Thiếu mã giao dịch (symbol).")
    try:
        data = await _chart_drawings_service(request).save_drawings(
            identity.principal, symbol=symbol, drawings=body.get("drawings", [])
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"status": "ok"} | data


@router.get("/api/chart/regime-probabilities", dependencies=[_CHART_API_POLICY])
async def market_regime_probabilities_api(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    bot_id: UUID,
    symbol: str,
    timeframe: str = MARKET_CHART_DEFAULT_TIMEFRAME,
    limit: Annotated[int, Query(ge=50, le=MARKET_CHART_MAX_LIMIT)] = 240,
) -> dict[str, Any]:
    """Xác suất chế độ thị trường HMM lọc nhân quả và cổng hiệu chuẩn (MI-5 / CRY-79); chỉ đọc."""
    response.headers["Cache-Control"] = "no-store"
    timeframe = (timeframe or "").strip() or MARKET_CHART_DEFAULT_TIMEFRAME
    if timeframe not in MARKET_CHART_INTERVAL_SECONDS:
        raise HTTPException(status_code=422, detail="Khung biểu đồ không được hỗ trợ.")
    chart_symbol = _chart_symbol(symbol)
    if chart_symbol is None:
        raise HTTPException(status_code=422, detail="Thiếu mã giao dịch (symbol).")
    try:
        payload = await _reporting_service(request).get_regime_probabilities(
            identity.principal,
            bot_id=bot_id,
            symbol=chart_symbol,
            timeframe=timeframe,
            limit=limit,
        )
    except BotReportError as error:
        raise _report_http_error(error) from error
    return {"status": "ok"} | payload


@router.get("/api/chart/strategy-diagnostics", dependencies=[_CHART_API_POLICY])
async def market_strategy_diagnostics_api(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    bot_id: UUID,
    symbol: str,
    timeframe: str = MARKET_CHART_DEFAULT_TIMEFRAME,
    strategy_id: str | None = None,
    limit: Annotated[int, Query(ge=60, le=MARKET_CHART_MAX_LIMIT)] = 480,
) -> dict[str, Any]:
    """Đèn chế độ thị trường MI-3 (CRY-77) và cảnh báo OOD MI-4 (CRY-78); chỉ đọc."""
    response.headers["Cache-Control"] = "no-store"
    timeframe = (timeframe or "").strip() or MARKET_CHART_DEFAULT_TIMEFRAME
    if timeframe not in MARKET_CHART_INTERVAL_SECONDS:
        raise HTTPException(status_code=422, detail="Khung biểu đồ không được hỗ trợ.")
    chart_symbol = _chart_symbol(symbol)
    if chart_symbol is None:
        raise HTTPException(status_code=422, detail="Thiếu mã giao dịch (symbol).")
    try:
        payload = await _reporting_service(request).get_strategy_diagnostics(
            identity.principal,
            bot_id=bot_id,
            symbol=chart_symbol,
            timeframe=timeframe,
            strategy_id=strategy_id,
            limit=limit,
        )
    except BotReportError as error:
        raise _report_http_error(error) from error
    return {"status": "ok"} | payload


@router.get("/api/chart/liquidation-heatmap", dependencies=[_CHART_API_POLICY])
async def market_liquidation_heatmap_api(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    bot_id: UUID,
    symbol: str,
    timeframe: str = MARKET_CHART_DEFAULT_TIMEFRAME,
    limit: Annotated[int, Query(ge=50, le=MARKET_CHART_MAX_LIMIT)] = 120,
) -> dict[str, Any]:
    """Đọc nhanh bản đồ nhiệt cụm thanh lý ước lượng (IND-4) cho symbol trên chart."""
    response.headers["Cache-Control"] = "no-store"
    timeframe = (timeframe or "").strip() or MARKET_CHART_DEFAULT_TIMEFRAME
    if timeframe not in MARKET_CHART_INTERVAL_SECONDS:
        raise HTTPException(status_code=422, detail="Khung biểu đồ không được hỗ trợ.")
    chart_symbol = _chart_symbol(symbol)
    if chart_symbol is None:
        raise HTTPException(status_code=422, detail="Thiếu mã giao dịch (symbol).")
    try:
        payload = await _reporting_service(request).get_liquidation_heatmap(
            identity.principal,
            bot_id=bot_id,
            symbol=chart_symbol,
            timeframe=timeframe,
            limit=limit,
        )
    except BotReportError as error:
        raise _report_http_error(error) from error
    return {"status": "ok"} | payload


def _resolve_strategy_card_id(
    strategy_id: str | None = None,
    strategy_release_id: str | None = None,
) -> str | None:
    """Tìm mã Strategy Card tương ứng nếu bot hoặc quyết định đang dùng Strategy Card."""
    from trading_bot.application.strategy_catalog import PRODUCT_CARD_IDS

    candidates = [
        str(value).strip()
        for value in (strategy_id, strategy_release_id)
        if value is not None and str(value).strip()
    ]
    for candidate in candidates:
        if candidate in PRODUCT_CARD_IDS:
            return candidate
        for card_id in PRODUCT_CARD_IDS:
            if candidate.startswith(f"{card_id}-") or candidate.startswith(f"{card_id}:"):
                return card_id
    return None


def _bot_analysis_links(
    *,
    bot_id: UUID | str,
    symbol: str | None = None,
    timeframe: str | None = None,
    strategy_id: str | None = None,
    strategy_release_id: str | None = None,
    bar_time: int | None = None,
) -> dict[str, Any]:
    """Dựng link phân tích / Microscope cho bot (hỗ trợ cả Strategy Card lẫn rule/release khác)."""
    bot_id_str = str(bot_id)
    card_id = _resolve_strategy_card_id(strategy_id, strategy_release_id)
    release = (strategy_release_id or strategy_id or "").strip() or None

    report_params: dict[str, str] = {"bot_id": bot_id_str}
    if symbol:
        report_params["symbol"] = symbol
    if timeframe:
        report_params["timeframe"] = timeframe
    if release:
        report_params["strategy"] = release
    reports_url = f"/admin/reports?{urlencode(report_params)}"
    bot_url = f"/admin/bots/{bot_id_str}"

    if card_id is not None:
        ms_params: dict[str, str] = {"bot_id": bot_id_str}
        if symbol:
            ms_params["symbol"] = symbol
        if timeframe:
            ms_params["timeframe"] = timeframe
        if release:
            ms_params["release_id"] = release
        if bar_time is not None:
            ms_params["bar_time"] = str(bar_time)
        primary_url = (
            f"/admin/strategy-cards/{quote(card_id, safe='')}/microscope?{urlencode(ms_params)}"
        )
        primary_label = "Mở Microscope (L0–L6)"
        primary_kind = "microscope"
    else:
        primary_url = reports_url
        primary_label = "Phân tích & Báo cáo bot"
        primary_kind = "reports"

    return {
        "kind": primary_kind,
        "url": primary_url,
        "label": primary_label,
        "strategy_card_id": card_id,
        "microscope_url": primary_url if primary_kind == "microscope" else None,
        "reports_url": reports_url,
        "bot_url": bot_url,
    }


@router.get("/api/chart/decision", dependencies=[_CHART_API_POLICY])
async def market_bar_decision_api(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    bot_id: UUID,
    time: Annotated[int, Query(ge=0)],
    timeframe: str = MARKET_CHART_DEFAULT_TIMEFRAME,
    symbol: str | None = None,
) -> dict[str, Any]:
    """Phân tích tại nến (CK-7): quyết định của bot được đánh giá khi nến ``time`` đóng."""
    response.headers["Cache-Control"] = "no-store"
    timeframe = (timeframe or "").strip() or MARKET_CHART_DEFAULT_TIMEFRAME
    if timeframe not in MARKET_CHART_INTERVAL_SECONDS:
        raise HTTPException(status_code=422, detail="Khung biểu đồ không được hỗ trợ.")
    chart_symbol = _chart_symbol(symbol) if symbol is not None else None
    interval = MARKET_CHART_INTERVAL_SECONDS[timeframe]
    if time % interval:
        raise HTTPException(status_code=422, detail="Thời điểm không trùng mốc mở nến.")
    bar_open = datetime.fromtimestamp(time, UTC)
    try:
        decision = await _reporting_service(request).get_decision_at(
            identity.principal,
            bot_id=bot_id,
            bar_open=bar_open,
            interval=timedelta(seconds=interval),
        )
    except BotReportError as error:
        raise _report_http_error(error) from error
    analysis_link = _bot_analysis_links(
        bot_id=bot_id,
        symbol=chart_symbol,
        timeframe=timeframe,
        strategy_id=(decision or {}).get("strategy_id"),
        strategy_release_id=(decision or {}).get("strategy_release_id"),
        bar_time=time,
    )
    return {
        "status": "ok",
        "bar_open": bar_open.isoformat(),
        "timeframe": timeframe,
        "decision": decision,
        "analysis_link": analysis_link,
    }


@router.get("/api/chart/validate", dependencies=[_CHART_API_POLICY])
async def market_chart_validate_api(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    bot_id: UUID,
    symbol: str,
    timeframe: str = MARKET_CHART_DEFAULT_TIMEFRAME,
) -> dict[str, Any]:
    """Nút "Kiểm dữ liệu" (CK-9): thiếu nến, trùng, OHLC sai, trễ, khoảng trống ingest."""
    response.headers["Cache-Control"] = "no-store"
    timeframe = (timeframe or "").strip() or MARKET_CHART_DEFAULT_TIMEFRAME
    if timeframe not in MARKET_CHART_INTERVAL_SECONDS:
        raise HTTPException(status_code=422, detail="Khung biểu đồ không được hỗ trợ.")
    chart_symbol = _chart_symbol(symbol)
    if chart_symbol is None:
        raise HTTPException(status_code=422, detail="Thiếu mã giao dịch (symbol).")
    try:
        report = await _reporting_service(request).validate_chart(
            identity.principal, bot_id=bot_id, symbol=chart_symbol, timeframe=timeframe
        )
    except BotReportError as error:
        raise _report_http_error(error) from error
    return {"status": "ok"} | report


@router.get("/api/chart/decisions", dependencies=[_CHART_API_POLICY])
async def market_chart_decisions_api(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    bot_id: UUID,
    offset: int = Query(default=0, ge=0, le=10000),
) -> dict[str, Any]:
    """Trang nhật ký 20 quyết định của bot (CK-9), chỉ quyết định khớp hash."""
    response.headers["Cache-Control"] = "no-store"
    try:
        log = await _reporting_service(request).get_decision_log(
            identity.principal, bot_id=bot_id, limit=20, offset=offset
        )
    except BotReportError as error:
        raise _report_http_error(error) from error
    return {"status": "ok"} | log


_HISTORY_PERIODS = {"today": None, "7d": timedelta(days=7), "30d": timedelta(days=30)}


@router.get("/api/chart/history", dependencies=[_CHART_API_POLICY])
async def market_chart_history_api(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    bot_id: UUID,
    symbol: str,
    period: str = "7d",
) -> dict[str, Any]:
    """Lịch sử lệnh PAPER đã đóng của mã đang xem (CK-9) kèm link xuất CSV có sẵn."""
    response.headers["Cache-Control"] = "no-store"
    if period not in _HISTORY_PERIODS:
        raise HTTPException(status_code=422, detail="Kỳ lịch sử chỉ nhận today, 7d hoặc 30d.")
    chart_symbol = _chart_symbol(symbol)
    if chart_symbol is None:
        raise HTTPException(status_code=422, detail="Thiếu mã giao dịch (symbol).")
    end = datetime.now(UTC)
    window = _HISTORY_PERIODS[period]
    start = (
        end.replace(hour=0, minute=0, second=0, microsecond=0) if window is None else end - window
    )
    try:
        trades = await _reporting_service(request).get_trade_history(
            identity.principal, bot_id=bot_id, symbol=chart_symbol, start=start, end=end
        )
    except BotReportError as error:
        raise _report_http_error(error) from error
    csv_query = urlencode(
        {"start": start.isoformat(), "end": end.isoformat(), "scope": "bot", "bot_id": str(bot_id)}
    )
    return {
        "status": "ok",
        "period": period,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "trades": trades,
        "csv_url": f"/admin/reports/export.csv?{csv_query}",
    }


@router.get("/api/chart/timeline", dependencies=[_CHART_API_POLICY])
async def market_chart_timeline_api(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    bot_id: UUID,
    symbol: str,
    period: str = "30d",
) -> dict[str, Any]:
    """Dòng thời gian CK-10 (tín hiệu, khớp PAPER, lịch vĩ mô AI-4 & nội bộ) theo chuẩn UTC."""
    response.headers["Cache-Control"] = "no-store"
    if period not in _HISTORY_PERIODS:
        raise HTTPException(
            status_code=422, detail="Kỳ dòng thời gian chỉ nhận today, 7d hoặc 30d."
        )
    chart_symbol = _chart_symbol(symbol)
    if chart_symbol is None:
        raise HTTPException(status_code=422, detail="Thiếu mã giao dịch (symbol).")
    now_utc = datetime.now(UTC)
    window = _HISTORY_PERIODS[period]
    start = (
        now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
        if window is None
        else now_utc - window
    )
    service = _reporting_service(request)
    try:
        trades = await service.get_trade_history(
            identity.principal, bot_id=bot_id, symbol=chart_symbol, start=start, end=now_utc
        )
    except BotReportError as error:
        raise _report_http_error(error) from error
    decision_log = await _decision_log_safe(service, identity.principal, bot_id=bot_id, limit=40)
    macro_h06 = await _macro_h06_status(service, identity.principal, bot_id=bot_id, now=now_utc)
    calendar_events = await _calendar_events(request, identity.principal)
    events = build_chart_timeline(
        symbol=chart_symbol,
        signals=decision_log.get("decisions") or (),
        trades=trades,
        official_macro_events=macro_h06.get("upcoming") or (),
        internal_calendar_events=calendar_events or (),
    )
    return {
        "status": "ok",
        "formula_version": TIMELINE_VERSION,
        "symbol": chart_symbol,
        "period": period,
        "events": events,
        "macro_h06": macro_h06,
    }


def _analyst_review(request: Request) -> AnalystReviewService:
    service = cast(
        AnalystReviewService | None, getattr(request.app.state, "analyst_review_service", None)
    )
    if service is None:
        raise HTTPException(status_code=503, detail="Trang phân tích AI chưa sẵn sàng.")
    return service


@router.get("/ai-analyses", dependencies=[permission_route(Permission.WORKSPACE_READ)])
async def ai_analyses_page(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    topic: str | None = None,
    valid: str | None = None,
) -> Response:
    """CRY-383: danh sách lượt AI Analyst (chỉ đọc), lọc theo chủ đề và kết quả validator."""
    valid_filter = {"yes": True, "no": False}.get(valid or "")
    try:
        data = await _analyst_review(request).list_runs(
            identity.principal, topic=topic or None, valid=valid_filter
        )
    except AnalystReviewError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    return _templates(request).TemplateResponse(
        request=request,
        name="admin/ai_analyses.html",
        context={
            "identity": identity,
            "csrf_token": await issue_admin_csrf_token(request),
            "runs": data["runs"],
            "topics": data["topics"],
            "topic": topic or "",
            "valid": valid or "",
        },
        headers={"Cache-Control": "no-store"},
    )


def _signal_outcome_review(request: Request) -> SignalOutcomeReviewService:
    service = cast(
        SignalOutcomeReviewService | None,
        getattr(request.app.state, "signal_outcome_review_service", None),
    )
    if service is None:
        raise HTTPException(status_code=503, detail="Trang kết quả tín hiệu chưa sẵn sàng.")
    return service


@router.get("/signal-outcomes", dependencies=[permission_route(Permission.WORKSPACE_READ)])
async def signal_outcomes_page(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    bot: str | None = None,
    release: str | None = None,
    symbol: str | None = None,
    timeframe: str | None = None,
    horizon: str | None = "4",
    period: str = "30",
) -> Response:
    """CRY-430: kết quả tín hiệu đã chấm (chỉ đọc), lọc theo bot/setup/coin/khung/horizon."""
    try:
        bot_id = UUID(bot.strip()) if bot and bot.strip() else None
    except ValueError:
        bot_id = None
    parsed_horizon = 4
    if horizon and horizon.strip():
        try:
            parsed_horizon = int(horizon.strip())
        except ValueError as error:
            raise HTTPException(status_code=422, detail="horizon phải là số nguyên.") from error
    try:
        data = await _signal_outcome_review(request).overview(
            identity.principal,
            bot_id=bot_id,
            release=(release or "")[:80] or None,
            symbol=(symbol or "")[:64] or None,
            timeframe=(timeframe or "")[:16] or None,
            horizon=parsed_horizon,
            period=(period or "30").strip() or "30",
        )
    except SignalOutcomeReviewError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    return _templates(request).TemplateResponse(
        request=request,
        name="admin/signal_outcomes.html",
        context={
            "identity": identity,
            "csrf_token": await issue_admin_csrf_token(request),
            "data": data,
        },
        headers={"Cache-Control": "no-store"},
    )


_REPORT_HASH = re.compile(r"^[0-9a-f]{64}$")


@router.get(
    "/run-reports/{report_hash}", dependencies=[permission_route(Permission.WORKSPACE_READ)]
)
async def run_report_page(
    request: Request,
    report_hash: str,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """CRY-380: Run Report đã lưu (bất biến) và các lượt AI đã đọc report này."""
    if not _REPORT_HASH.fullmatch(report_hash):
        raise HTTPException(status_code=404, detail="Không tìm thấy Run Report.")
    try:
        report = await _analyst_review(request).get_report(identity.principal, report_hash)
    except AnalystReviewError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    return _templates(request).TemplateResponse(
        request=request,
        name="admin/run_report.html",
        context={
            "identity": identity,
            "csrf_token": await issue_admin_csrf_token(request),
            "report": report,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get(
    "/run-reports/{report_hash}/report.json",
    dependencies=[permission_route(Permission.WORKSPACE_READ)],
)
async def run_report_json(
    request: Request,
    report_hash: str,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Tải nguyên văn JSON đã lưu (đúng dữ liệu AI đọc, không gắn bối cảnh)."""
    if not _REPORT_HASH.fullmatch(report_hash):
        raise HTTPException(status_code=404, detail="Không tìm thấy Run Report.")
    try:
        report = await _analyst_review(request).get_report(identity.principal, report_hash)
    except AnalystReviewError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    body = json.dumps(report["payload"], ensure_ascii=False, sort_keys=True, indent=2)
    return Response(
        content=body,
        media_type="application/json",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="run-report-{report_hash[:12]}.json"',
        },
    )


@router.get("/ai-analyses/{run_id}", dependencies=[permission_route(Permission.WORKSPACE_READ)])
async def ai_analysis_detail(
    request: Request,
    run_id: UUID,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """CRY-383: một lượt AI Analyst — đầu ra, lỗi validator, bối cảnh, backtest đề xuất."""
    try:
        run = await _analyst_review(request).get_run(identity.principal, run_id)
    except AnalystReviewError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    return _templates(request).TemplateResponse(
        request=request,
        name="admin/ai_analysis_detail.html",
        context={
            "identity": identity,
            "csrf_token": await issue_admin_csrf_token(request),
            "run": run,
        },
        headers={"Cache-Control": "no-store"},
    )


def _calendar_service(request: Request) -> EconomicCalendarService:
    service = cast(
        EconomicCalendarService | None,
        getattr(request.app.state, "economic_calendar_service", None),
    )
    if service is None:
        raise HTTPException(status_code=503, detail="Lịch sự kiện chưa sẵn sàng.")
    return service


def _calendar_http_error(error: EconomicCalendarError) -> HTTPException:
    return HTTPException(status_code=error.status_code, detail=error.message)


_CALENDAR_NOTICES = {
    "created": "Đã thêm sự kiện mới vào lịch nội bộ.",
    "updated": "Đã cập nhật sự kiện kinh tế.",
    "deleted": "Đã xóa sự kiện khỏi lịch nội bộ.",
}


@router.get("/calendar", dependencies=[permission_route(Permission.WORKSPACE_READ)])
async def economic_calendar_page(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    edit: str | None = None,
    notice: str | None = None,
) -> Response:
    """Lịch sự kiện kinh tế do owner nhập (CK-10): 30 ngày tới và 7 ngày qua."""
    parsed_edit: UUID | None = None
    if edit and edit.strip():
        try:
            parsed_edit = UUID(edit.strip())
        except ValueError as error:
            raise HTTPException(status_code=422, detail="edit phải là UUID hợp lệ.") from error
    now = datetime.now(UTC)
    cal_service = _calendar_service(request)
    macro_loader = getattr(cal_service, "list_macro_calendar", None)

    async def _load_macro() -> dict[str, Any]:
        if not inspect.iscoroutinefunction(macro_loader):
            return {"sources": [], "events": []}
        raw_macro = await macro_loader(
            identity.principal,
            start=now - timedelta(days=7),
            end=now + timedelta(days=90),
            as_of=now,
        )
        return dict(raw_macro) if isinstance(raw_macro, Mapping) else {"sources": [], "events": []}

    try:
        events, macro_calendar, csrf_token = await asyncio.gather(
            cal_service.list_between(
                identity.principal, start=now - timedelta(days=7), end=now + timedelta(days=30)
            ),
            _load_macro(),
            _auth_service(request).issue_csrf_token(read_session_cookie(request)),
        )
    except EconomicCalendarError as error:
        raise _calendar_http_error(error) from error
    editing = (
        next((event for event in events if event["id"] == str(parsed_edit)), None)
        if parsed_edit
        else None
    )
    return _templates(request).TemplateResponse(
        request=request,
        name="admin/economic_calendar.html",
        context={
            "identity": identity,
            "csrf_token": csrf_token,
            "events": events,
            "macro_sources": macro_calendar.get("sources", []),
            "macro_events": macro_calendar.get("events", []),
            "editing": editing,
            "calendar_notice": _CALENDAR_NOTICES.get(notice or ""),
            "can_write": authorize(identity.principal, Permission.SETTINGS_WRITE),
            "impacts": [(key, IMPACT_LABELS_VI[key]) for key in ("HIGH", "MEDIUM", "LOW")],
            "timezones": CALENDAR_TIMEZONES,
            "editing_local": (
                datetime.fromisoformat(editing["event_at"])
                .astimezone(ZoneInfo("Asia/Ho_Chi_Minh"))
                .strftime("%Y-%m-%dT%H:%M")
                if editing
                else ""
            ),
            "now": now,
        },
        headers={"Cache-Control": "no-store"},
    )


CALENDAR_TIMEZONES = {
    "Asia/Ho_Chi_Minh": "Giờ Việt Nam (UTC+7)",
    "America/New_York": "Giờ New York (theo DST)",
    "UTC": "UTC",
}


def _calendar_input(values: dict[str, str]) -> EconomicEventInput:
    """Ghép ô ``datetime-local`` (không múi giờ) với múi giờ đã chọn thành thời điểm có múi giờ."""
    zone_name = values.get("event_tz", "")
    if zone_name not in CALENDAR_TIMEZONES:
        raise HTTPException(status_code=422, detail="Múi giờ không hợp lệ.")
    try:
        local = datetime.fromisoformat(values.get("event_local", "").strip())
        if local.tzinfo is not None:
            raise ValueError("Thời điểm nhập không được kèm múi giờ.")
        moment = local.replace(tzinfo=ZoneInfo(zone_name))
        return EconomicEventInput.parse(
            title=values.get("title", ""),
            region=values.get("region", ""),
            impact=values.get("impact", ""),
            event_at=moment.isoformat(),
            note=values.get("note"),
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


def _calendar_redirect(notice: str | None = None) -> Response:
    location = (
        f"/admin/calendar?notice={notice}" if notice in _CALENDAR_NOTICES else "/admin/calendar"
    )
    return Response(status_code=303, headers={"Location": location, "Cache-Control": "no-store"})


def _calendar_reason(values: dict[str, str]) -> str:
    reason = values.get("reason", "").strip()
    if not 3 <= len(reason) <= 300:
        raise HTTPException(status_code=422, detail="Lý do thay đổi cần 3–300 ký tự.")
    return reason


@router.post(
    "/calendar",
    dependencies=[
        permission_route(
            Permission.SETTINGS_WRITE,
            csrf=CsrfMode.FORM,
            denied_detail="Không đủ quyền chỉnh sửa lịch sự kiện kinh tế.",
        )
    ],
)
async def economic_calendar_create(
    request: Request, identity: Annotated[AuthIdentity, Depends(current_identity)]
) -> Response:
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    data = _calendar_input(values)
    try:
        await _calendar_service(request).create(
            identity.principal, data, reason=_calendar_reason(values)
        )
    except EconomicCalendarError as error:
        raise _calendar_http_error(error) from error
    return _calendar_redirect("created")


@router.post(
    "/calendar/{event_id}",
    dependencies=[
        permission_route(
            Permission.SETTINGS_WRITE,
            csrf=CsrfMode.FORM,
            denied_detail="Không đủ quyền chỉnh sửa lịch sự kiện kinh tế.",
        )
    ],
)
async def economic_calendar_update(
    event_id: UUID, request: Request, identity: Annotated[AuthIdentity, Depends(current_identity)]
) -> Response:
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    data = _calendar_input(values)
    try:
        await _calendar_service(request).update(
            identity.principal, event_id, data, reason=_calendar_reason(values)
        )
    except EconomicCalendarError as error:
        raise _calendar_http_error(error) from error
    return _calendar_redirect("updated")


@router.post(
    "/calendar/{event_id}/delete",
    dependencies=[
        permission_route(
            Permission.SETTINGS_WRITE,
            csrf=CsrfMode.FORM,
            denied_detail="Không đủ quyền chỉnh sửa lịch sự kiện kinh tế.",
        )
    ],
)
async def economic_calendar_delete(
    event_id: UUID, request: Request, identity: Annotated[AuthIdentity, Depends(current_identity)]
) -> Response:
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    try:
        await _calendar_service(request).delete(
            identity.principal, event_id, reason=_calendar_reason(values)
        )
    except EconomicCalendarError as error:
        raise _calendar_http_error(error) from error
    return _calendar_redirect("deleted")


_KILLZONE_NOTICES = {
    "updated": "Đã cập nhật bảng giờ killzone ICT và ghi nhật ký kiểm toán.",
}


def _killzone_schedule_service(request: Request) -> KillzoneScheduleService:
    service = cast(
        KillzoneScheduleService | None,
        getattr(request.app.state, "killzone_schedule_service", None),
    )
    if service is None:
        service = KillzoneScheduleService(getattr(request.app.state, "session_factory", None))
        request.app.state.killzone_schedule_service = service
    return service


@router.get(
    "/ict-killzones",
    dependencies=[
        permission_route(
            Permission.SETTINGS_READ,
            denied_detail="Không đủ quyền xem cấu hình bảng giờ killzone ICT.",
        )
    ],
)
async def ict_killzones_page(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    notice: str | None = None,
) -> Response:
    """Trang cấu hình bảng giờ killzone ICT và cửa sổ macro ``xx:50–xx:10`` (CRY-223)."""
    csrf_token = await _auth_service(request).issue_csrf_token(read_session_cookie(request))
    schedule = _killzone_schedule_service(request).get_for_workspace(
        identity.principal.workspace_id
    )
    base_rows = [item for item in schedule.definitions if item.kind != "macro"]
    return _templates(request).TemplateResponse(
        request=request,
        name="admin/ict_killzones.html",
        context={
            "identity": identity,
            "csrf_token": csrf_token,
            "schedule": schedule,
            "base_rows": base_rows,
            "macro_hours": set(schedule.macro_hours),
            "all_hours": list(range(24)),
            "killzone_notice": _KILLZONE_NOTICES.get(notice or ""),
            "can_write": authorize(identity.principal, Permission.SETTINGS_WRITE),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post(
    "/ict-killzones",
    dependencies=[
        permission_route(
            Permission.SETTINGS_WRITE,
            csrf=CsrfMode.FORM,
            denied_detail="Không đủ quyền chỉnh sửa bảng giờ killzone ICT.",
        )
    ],
)
async def ict_killzones_update(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Lưu bảng giờ killzone ICT & giờ macro do owner chọn, tăng version và ghi audit (CRY-223)."""
    multi_fields = frozenset(
        {"kz_key", "kz_label", "kz_kind", "kz_start", "kz_end", "macro_hours"}
    )
    values = await _parse_form(request, multi_value_fields=multi_fields)
    await _verify_form_csrf(request, values)

    macro_hours: list[int] = []
    raw_macro = values.get("macro_hours", "").strip()
    if raw_macro:
        for item in raw_macro.splitlines():
            part = item.strip()
            if not part:
                continue
            try:
                macro_hours.append(int(part))
            except ValueError as exc:
                raise HTTPException(status_code=422, detail="Giờ macro không hợp lệ.") from exc

    keys = values.get("kz_key", "").splitlines()
    labels = values.get("kz_label", "").splitlines()
    kinds = values.get("kz_kind", "").splitlines()
    starts = values.get("kz_start", "").splitlines()
    ends = values.get("kz_end", "").splitlines()
    if not (len(keys) == len(labels) == len(kinds) == len(starts) == len(ends)) or not keys:
        raise HTTPException(status_code=422, detail="Dữ liệu bảng giờ killzone không đầy đủ.")
    rows = [
        {"key": k, "label_vi": lbl, "kind": knd, "start": st, "end": en}
        for k, lbl, knd, st, en in zip(keys, labels, kinds, starts, ends, strict=True)
    ]
    try:
        await _killzone_schedule_service(request).update_for_workspace(
            identity.principal,
            rows=rows,
            macro_hours=macro_hours,
            reason=values.get("reason", ""),
        )
    except KillzoneScheduleError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    return Response(
        status_code=303,
        headers={"Location": "/admin/ict-killzones?notice=updated", "Cache-Control": "no-store"},
    )


SCANNER_VOLUME_CHOICES = (0, 1_000_000, 5_000_000, 10_000_000, 50_000_000, 100_000_000)
SCANNER_RANGE_MIN_CHOICES = (0, 5, 10, 20, 30)
SCANNER_RANGE_MAX_CHOICES = (20, 40, 60, 100, 1000)


def _scanner_service(request: Request) -> MarketScannerService:
    service = cast(
        MarketScannerService | None, getattr(request.app.state, "market_scanner_service", None)
    )
    if service is None:
        raise HTTPException(status_code=503, detail="Bộ quét chưa sẵn sàng.")
    return service


def _scanner_params(values: Mapping[str, str]) -> tuple[str, ScanCriteria]:
    """Tiêu chí chỉ nhận giá trị trong danh sách chọn (không nhập tự do)."""
    timeframe = (values.get("timeframe") or "").strip() or "4h"
    try:
        volume = int((values.get("min_volume") or "").strip() or "1000000")
        range_min = int((values.get("range_min") or "").strip() or "0")
        range_max = int((values.get("range_max") or "").strip() or "1000")
    except ValueError as error:
        raise HTTPException(status_code=422, detail="Tiêu chí quét không hợp lệ.") from error
    if (
        timeframe not in SCAN_INTERVALS
        or volume not in SCANNER_VOLUME_CHOICES
        or range_min not in SCANNER_RANGE_MIN_CHOICES
        or range_max not in SCANNER_RANGE_MAX_CHOICES
        or range_min >= range_max
    ):
        raise HTTPException(status_code=422, detail="Tiêu chí quét không hợp lệ.")
    return timeframe, ScanCriteria(
        min_quote_volume_24h=float(volume),
        range_min_pct=float(range_min),
        range_max_pct=float(range_max),
    )


@router.get("/scanner", dependencies=[permission_route(Permission.WORKSPACE_READ)])
async def market_scanner_page(
    request: Request, identity: Annotated[AuthIdentity, Depends(current_identity)]
) -> Response:
    """Bộ quét thị trường (CK-11) trên nến đã lưu; chỉ xem, không gọi mạng sàn."""
    timeframe, criteria = _scanner_params(dict(request.query_params))
    service = _scanner_service(request)
    try:
        result = await service.scan(identity.principal, timeframe=timeframe, criteria=criteria)
        runs = await service.recent_runs(identity.principal)
    except MarketScannerError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    csrf_token = await _auth_service(request).issue_csrf_token(read_session_cookie(request))
    symbols = [row["symbol"] for row in result["rows"]] + [
        row["symbol"] for row in result["excluded"]
    ]
    return _templates(request).TemplateResponse(
        request=request,
        name="admin/market_scanner.html",
        context={
            "identity": identity,
            "csrf_token": csrf_token,
            "result": result,
            "runs": runs,
            "timeframe": timeframe,
            "criteria": criteria,
            "volume_choices": SCANNER_VOLUME_CHOICES,
            "range_min_choices": SCANNER_RANGE_MIN_CHOICES,
            "range_max_choices": SCANNER_RANGE_MAX_CHOICES,
            "watch_choices": coin_choices((), only=tuple(sorted(set(symbols)))),
            "logged": request.query_params.get("logged") == "1",
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post(
    "/scanner",
    dependencies=[permission_route(Permission.WORKSPACE_READ, csrf=CsrfMode.FORM)],
)
async def market_scanner_run(
    request: Request, identity: Annotated[AuthIdentity, Depends(current_identity)]
) -> Response:
    """Chạy quét và ghi nhật ký (audit) rồi quay về trang kết quả với cùng tiêu chí."""
    values = await _parse_form(request)
    await _verify_form_csrf(request, values)
    timeframe, criteria = _scanner_params(values)
    try:
        await _scanner_service(request).scan(
            identity.principal, timeframe=timeframe, criteria=criteria, record=True
        )
    except MarketScannerError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error
    query = urlencode(
        {
            "timeframe": timeframe,
            "min_volume": int(criteria.min_quote_volume_24h),
            "range_min": int(criteria.range_min_pct),
            "range_max": int(criteria.range_max_pct),
            "logged": 1,
        }
    )
    return Response(
        status_code=303,
        headers={"Location": f"/admin/scanner?{query}", "Cache-Control": "no-store"},
    )


@router.get("/api/strategy-cards", dependencies=[permission_route(Permission.WORKSPACE_READ)])
async def strategy_cards_api(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> dict[str, Any]:
    """Trả về JSON danh sách Strategy Cards có sẵn trong workspace."""
    response.headers["Cache-Control"] = "no-store"
    service = _strategy_card_service(request)
    cards = await service.list_strategy_cards(identity.principal)
    return {
        "status": "success",
        "total": len(cards),
        "cards": [c.to_dict() for c in cards],
    }


@router.get("/api/strategy-releases", dependencies=[permission_route(Permission.WORKSPACE_READ)])
async def strategy_releases_api(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> Response:
    """Trả về JSON danh sách release từ catalog kèm trạng thái hiện hành trong workspace."""
    response.headers["Cache-Control"] = "no-store"
    try:
        releases = await _strategy_release_service(request).list_releases(identity.principal)
    except StrategyReleaseAdminError as error:
        return JSONResponse(
            {"status": "error", "code": error.reason_code, "detail": error.message},
            status_code=error.status_code,
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(
        {
            "status": "success",
            "total": len(releases),
            "releases": [r.to_dict() for r in releases],
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post(
    "/api/strategy-releases/publish",
    dependencies=[owner_route(csrf=CsrfMode.HEADER, denied_code="CONTROL_PERMISSION_DENIED")],
)
async def publish_strategy_release_api(
    payload: StrategyReleaseActionRequest,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_csrf)],
) -> Response:
    """API công bố một `strategy_release` từ catalog vào workspace (Owner + MFA + CSRF)."""
    try:
        with http_step_up_scope(request):
            updated = await _strategy_release_service(request).publish_release(
                identity.principal,
                release_id=payload.release_id,
                reason=payload.reason,
                expected_content_hash=payload.content_hash,
                approval_id=payload.approval_id,
                environment=payload.environment,
            )
    except ActionChallengeError as error:
        return JSONResponse(
            {"status": "error", "code": error.code, "detail": error.message},
            status_code=error.status_code,
            headers={"Cache-Control": "no-store"},
        )
    except StrategyReleaseAdminError as error:
        return JSONResponse(
            {"status": "error", "code": error.reason_code, "detail": error.message},
            status_code=error.status_code,
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(
        {"status": "success", "release": updated.to_dict()},
        headers={"Cache-Control": "no-store"},
    )


@router.post(
    "/api/strategy-releases/retire",
    dependencies=[owner_route(csrf=CsrfMode.HEADER, denied_code="CONTROL_PERMISSION_DENIED")],
)
async def retire_strategy_release_api(
    payload: StrategyReleaseActionRequest,
    request: Request,
    identity: Annotated[AuthIdentity, Depends(require_csrf)],
) -> Response:
    """API thu hồi một `strategy_release` trong workspace (Owner + MFA + CSRF)."""
    try:
        with http_step_up_scope(request):
            updated = await _strategy_release_service(request).retire_release(
                identity.principal,
                release_id=payload.release_id,
                reason=payload.reason,
                expected_content_hash=payload.content_hash,
                approval_id=payload.approval_id,
                environment=payload.environment,
            )
    except ActionChallengeError as error:
        return JSONResponse(
            {"status": "error", "code": error.code, "detail": error.message},
            status_code=error.status_code,
            headers={"Cache-Control": "no-store"},
        )
    except StrategyReleaseAdminError as error:
        return JSONResponse(
            {"status": "error", "code": error.reason_code, "detail": error.message},
            status_code=error.status_code,
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(
        {"status": "success", "release": updated.to_dict()},
        headers={"Cache-Control": "no-store"},
    )


@router.get(
    "/strategy-cards/{card_id}/microscope",
    dependencies=[permission_route(Permission.WORKSPACE_READ)],
)
async def strategy_card_microscope_page(
    card_id: str,
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    bot_id: str | None = None,
    symbol: str | None = None,
    timeframe: str | None = None,
    release_id: str | None = None,
    bar_time: str | None = None,
) -> Response:
    """Hiển thị không gian làm việc Soi kính hiển vi (Microscope Replay Workspace)."""
    response.headers["Cache-Control"] = "no-store"
    parsed_bar_time: int | None = None
    if bar_time and bar_time.strip():
        try:
            parsed_bar_time = int(bar_time.strip())
        except ValueError as error:
            raise HTTPException(status_code=422, detail="bar_time phải là số nguyên.") from error
    card_service = _strategy_card_service(request)
    microscope_service = _microscope_service(request)

    card = await card_service.get_domain_card(identity.principal, card_id)
    if card is None:
        raise HTTPException(
            status_code=404,
            detail=f"Không tìm thấy Strategy Card với mã định danh '{card_id}'",
        )

    presets = microscope_service.get_presets()
    initial_preset = presets[0] if presets else None
    initial_trace = None
    if initial_preset:
        initial_trace = microscope_service.inspect_bar(
            card=card,
            ohlcv=initial_preset.ohlcv,
            context=initial_preset.context,
        )

    chart_context: dict[str, Any] | None = None
    if bot_id and bot_id.strip():
        chart_params: dict[str, str] = {"bot_id": bot_id.strip()}
        if symbol and symbol.strip():
            chart_params["symbol"] = symbol.strip().upper()
        if timeframe and timeframe.strip() in MARKET_CHART_INTERVAL_SECONDS:
            chart_params["timeframe"] = timeframe.strip()
        chart_context = {
            "bot_id": bot_id.strip(),
            "symbol": chart_params.get("symbol"),
            "timeframe": chart_params.get("timeframe"),
            "release_id": release_id.strip() if release_id and release_id.strip() else None,
            "bar_time": parsed_bar_time,
            "chart_url": f"/admin/chart?{urlencode(chart_params)}",
            "bot_url": f"/admin/bots/{quote(bot_id.strip(), safe='')}",
        }

    templates = _templates(request)
    return templates.TemplateResponse(
        request=request,
        name="admin/microscope_replay.html",
        context={
            "identity": identity,
            "csrf_token": await issue_admin_csrf_token(request),
            "card": card,
            "card_hash": compute_canonical_hash(card),
            "presets": presets,
            "presets_data": [p.to_dict() for p in presets],
            "initial_preset": initial_preset,
            "initial_trace": initial_trace,
            "chart_context": chart_context,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post(
    "/api/strategy-cards/{card_id}/inspect-bar",
    dependencies=[
        permission_route(
            Permission.WORKSPACE_READ,
            csrf=CsrfMode.NONE,
            csrf_exempt_reason="Mô phỏng chỉ đọc một nến không thay đổi trạng thái hệ thống.",
        )
    ],
)
async def inspect_bar_api(
    card_id: str,
    payload: InspectBarRequest,
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> dict[str, Any]:
    """API thực thi soi vết nến tức thời qua 7 tầng L0->L6 trả về MicroscopeTrace."""
    response.headers["Cache-Control"] = "no-store"
    card_service = _strategy_card_service(request)
    microscope_service = _microscope_service(request)

    card = await card_service.get_domain_card(identity.principal, card_id)
    if card is None:
        raise HTTPException(
            status_code=404,
            detail=f"Không tìm thấy Strategy Card với mã định danh '{card_id}'",
        )

    trace = microscope_service.inspect_bar(
        card=card,
        ohlcv=payload.ohlcv.model_dump(),
        context=payload.context.model_dump(exclude_none=True) if payload.context else None,
    )

    return {
        "status": "success",
        "trace": trace.to_dict(),
    }


def _sanitize_csv_cell(value: Any) -> str:
    """Chống CSV formula injection khi mở bằng Excel/Google Sheets, giữ nguyên số âm hợp lệ."""
    text = "" if value is None else str(value)
    if not text:
        return ""
    if text[0] in ("=", "+", "@", "\t", "\r"):
        return f"'{text}"
    if text[0] == "-":
        try:
            Decimal(text)
        except InvalidOperation:
            return f"'{text}"
    return text


@router.get(
    "/api/workers/readiness",
    dependencies=[permission_route(Permission.WORKSPACE_READ)],
)
async def workers_readiness(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> dict[str, Any]:
    """Trả readiness reason-coded của các worker cho admin-web (CRY-375)."""
    response.headers["Cache-Control"] = "no-store"
    workers = await _collect_worker_readiness(request, workspace_id=identity.principal.workspace_id)
    return {"workers": workers}


@router.get(
    "/api/workbench/metrics-alerts",
    dependencies=[permission_route(Permission.WORKSPACE_READ)],
)
async def workbench_metrics_alerts(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> dict[str, Any]:
    """Trả metric freshness/coverage/lag/latency và cảnh báo tiếng Việt WP-07E (CRY-376)."""
    from trading_bot.admin.workbench_metrics_service import collect_workbench_metrics_alerts
    from trading_bot.application.outbox import UnitOfWork
    from trading_bot.observability.workbench_metrics import evaluate_workbench_metrics_and_alerts

    response.headers["Cache-Control"] = "no-store"
    sessions = getattr(request.app.state, "session_factory", None)
    if sessions is None:
        return evaluate_workbench_metrics_and_alerts().to_dict()
    async with UnitOfWork(sessions, workspace_id=identity.principal.workspace_id) as unit:
        report = await collect_workbench_metrics_alerts(
            unit.session,
            workspace_id=identity.principal.workspace_id,
        )
    return report.to_dict()


@router.get(
    "/api/telegram/deliveries",
    dependencies=[permission_route(Permission.WORKSPACE_READ)],
)
async def telegram_delivery_dashboard_api(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    bot_id: UUID | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Đọc trạng thái liên kết, đăng ký và lịch sử delivery Telegram không lộ chat ID (CRY-347)."""
    from trading_bot.admin.telegram_delivery_service import list_telegram_delivery_dashboard
    from trading_bot.application.outbox import UnitOfWork

    response.headers["Cache-Control"] = "no-store"
    sessions = getattr(request.app.state, "session_factory", None)
    if sessions is None:
        from trading_bot.admin.telegram_delivery_service import _empty_dashboard_payload

        return _empty_dashboard_payload()
    async with UnitOfWork(sessions, workspace_id=identity.principal.workspace_id) as unit:
        return await list_telegram_delivery_dashboard(
            unit.session,
            workspace_id=identity.principal.workspace_id,
            bot_id=bot_id,
            limit=limit,
        )


@router.post(
    "/api/telegram/test-message",
    dependencies=[owner_route(csrf=CsrfMode.HEADER)],
)
async def telegram_send_test_message_api(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(require_csrf)],
) -> dict[str, Any]:
    """Gửi tin nhắn thử Telegram từ Admin Web, có audit và không tạo signal/order (CRY-347)."""
    from trading_bot.admin.telegram_delivery_service import send_telegram_test_message
    from trading_bot.application.outbox import UnitOfWork

    response.headers["Cache-Control"] = "no-store"
    sessions = getattr(request.app.state, "session_factory", None)
    if sessions is None:
        raise HTTPException(status_code=503, detail="Cơ sở dữ liệu chưa sẵn sàng.")
    sender = getattr(request.app.state, "telegram_sender", None)
    req_id = request.headers.get("X-Correlation-Id", "").strip() or None
    try:
        async with UnitOfWork(sessions, workspace_id=identity.principal.workspace_id) as unit:
            return await send_telegram_test_message(
                unit.session,
                workspace_id=identity.principal.workspace_id,
                membership_id=identity.principal.membership_id,
                sender=sender,
                request_id=req_id,
            )
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


@router.get(
    "/api/operations/health",
    dependencies=[
        permission_route(
            Permission.WORKSPACE_READ,
            bot_scope=BotScopePolicy(BotPermission.READ, param_name=None, param_location="service"),
        )
    ],
)
async def operations_health(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> dict[str, Any]:
    """Cung cấp ảnh chụp sức khỏe vận hành đã che bí mật và gắn correlation_id (OPS07A/B)."""
    response.headers["Cache-Control"] = "no-store"
    now_utc = datetime.now(UTC)
    correlation_id = (
        request.headers.get("X-Correlation-Id", "").strip() or f"corr-{uuid4().hex[:12]}"
    )

    try:
        operations = _operations(request, identity)
        runtime = [_runtime_dict(item) for item in await operations.list_bots()]
        workspace = (
            _runtime_dict(await operations.workspace_status())
            if hasattr(operations, "workspace_status")
            else {"kill_state": "ACTIVE", "revision": 1}
        )
    except BotAdminError as error:
        raise HTTPException(status_code=error.status_code, detail=error.message) from error

    return await _build_operations_health_data(
        workspace_id=str(identity.principal.workspace_id),
        runtime=runtime,
        workspace=workspace,
        correlation_id=correlation_id,
        now_utc=now_utc,
        request=request,
        actor_membership_id=identity.principal.membership_id,
    )


@router.post(
    "/api/operations/breaker/resume",
    dependencies=[
        permission_route(
            Permission.RUNTIME_RESUME,
            csrf=CsrfMode.FORM,
            denied_detail="Không đủ quyền mở lại cầu dao vận hành.",
        )
    ],
)
async def operations_breaker_resume(
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    bot_id: UUID | None = None,
    reason: str = "",
    csrf_token: str = "",
) -> dict[str, Any]:
    """Mở lại Circuit Breaker bền vững qua quyền riêng + MFA + lý do tiếng Việt (OPS07B)."""
    response.headers["Cache-Control"] = "no-store"
    principal = identity.principal
    if not authorize(principal, Permission.RUNTIME_RESUME):
        raise HTTPException(
            status_code=403,
            detail="Không đủ quyền mở lại cầu dao vận hành.",
            headers={"Cache-Control": "no-store"},
        )
    try:
        await _auth_service(request).verify_csrf(read_session_cookie(request), csrf_token)
    except AuthenticationFailure as error:
        raise HTTPException(status_code=403, detail=error.message) from error
    try:
        step_up_proof = extract_step_up_proof(request)
    except ActionChallengeError as error:
        raise HTTPException(status_code=error.status_code, detail=error.as_detail()) from error
    app_settings = getattr(request.app.state, "settings", None)
    challenge_service = getattr(request.app.state, "action_challenge_service", None)
    step_up_strict = bool(
        app_settings is not None
        and (
            app_settings.is_action_step_up_required
            or (
                app_settings.app_env == "test"
                and app_settings.action_step_up_required is None
                and challenge_service is not None
            )
        )
    )
    if step_up_proof is not None or step_up_strict:
        await enforce_endpoint_step_up(
            request,
            principal,
            action=ACTION_BREAKER_RESUME,
            payload=breaker_resume_payload(bot_id=bot_id, reason=reason),
        )
        recent_mfa = True
    else:
        recent_mfa = (
            principal.mfa_verified_at is not None
            and principal.mfa_method is MfaMethod.TOTP
            and datetime.now(UTC) - principal.mfa_verified_at <= RECENT_MFA_LIFETIME
        )
    health_service = getattr(request.app.state, "operational_health_service", None)
    if health_service is None:
        session_factory = getattr(request.app.state, "session_factory", None)
        if session_factory is not None:
            health_service = OperationalHealthService(session_factory)
    if health_service is None:
        raise HTTPException(
            status_code=503,
            detail="Dịch vụ lưu trạng thái cầu dao chưa sẵn sàng.",
            headers={"Cache-Control": "no-store"},
        )
    try:
        resumed = await health_service.resume_breaker(
            workspace_id=principal.workspace_id,
            bot_id=bot_id,
            operator_membership_id=principal.membership_id,
            operator_id=identity.email,
            mfa_verified=recent_mfa,
            approval_reason=reason,
        )
    except CircuitBreakerResumeDenied as error:
        raise HTTPException(
            status_code=409,
            detail=str(error),
            headers={"Cache-Control": "no-store"},
        ) from error
    except AdminTelemetryScopeDenied as error:
        raise HTTPException(
            status_code=403,
            detail="Quyền telemetry vận hành đã thay đổi; hãy tải lại trang rồi thử lại.",
            headers={"Cache-Control": "no-store"},
        ) from error
    return {
        "state": resumed.state.value,
        "entry_allowed": resumed.entry_allowed,
        "revision": resumed.revision,
        "detail_vi": resumed.detail_vi,
    }


# Cột CSV khớp khóa thật của dòng trade (`domain/portfolio/reporting.py::_trade_row`). Không có
# đòn bẩy hay MFE/MAE vì ledger chưa ghi các giá trị này — không xuất cột rỗng gây hiểu nhầm.
REPORT_CSV_FIELDS: tuple[str, ...] = (
    "trade_id",
    "bot_id",
    "symbol",
    "side",
    "quote_asset",
    "opened_at",
    "closed_at",
    "quantity",
    "entry_price",
    "exit_price",
    "gross_pnl",
    "fee_total",
    "funding_total",
    "slippage_total",
    "total_cost",
    "net_pnl",
    "mfe_pct",
    "mae_pct",
    "entry_reason",
    "exit_reason",
    "exit_fill_reasons",
)


def _format_exit_fill_reasons(fills: object) -> str:
    """Tóm tắt lý do thoát từng exit fill theo thứ tự ledger (ví dụ TP1 rồi TP2/SL)."""
    if not isinstance(fills, list):
        return ""
    parts: list[str] = []
    for fill in fills:
        if not isinstance(fill, dict) or fill.get("role") != "EXIT":
            continue
        reason = fill.get("exit_reason") or fill.get("position_event_type") or "EXIT"
        price = fill.get("price")
        quantity = fill.get("quantity")
        if price is not None and quantity is not None:
            parts.append(f"{reason}@{price}({quantity})")
        elif price is not None:
            parts.append(f"{reason}@{price}")
        else:
            parts.append(str(reason))
    return "; ".join(parts)


def _report_csv_row(trade: dict[str, Any]) -> dict[str, Any]:
    """Một dòng CSV từ dòng trade của báo cáo; giá vào/ra là bình quân gia quyền fill ledger."""
    entry_quantity, entry_price = _fill_summary(trade.get("fills"), "ENTRY")
    _exit_quantity, exit_price = _fill_summary(trade.get("fills"), "EXIT")
    row = {key: trade.get(key) for key in REPORT_CSV_FIELDS}
    row.update(
        quantity=entry_quantity,
        entry_price=entry_price,
        exit_price=exit_price,
        exit_fill_reasons=_format_exit_fill_reasons(trade.get("fills")),
    )
    return {key: "" if value is None else value for key, value in row.items()}


@router.get(
    "/reports/export.csv",
    dependencies=[
        permission_route(
            Permission.WORKSPACE_READ,
            bot_scope=BotScopePolicy(
                BotPermission.REPORT_READ, param_name="bot_id", param_location="query"
            ),
        )
    ],
)
async def export_reports_csv(
    request: Request,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    start: datetime,
    end: datetime,
    scope: str = "bot",
    bot_id: str | None = None,
    symbol: str | None = None,
    side: str | None = None,
    timeframe: str | None = None,
    strategy: str | None = None,
    session_name: str | None = None,
    weekday: str | None = None,
) -> Response:
    """Xuất giao dịch PAPER đã đóng ra CSV an toàn (WB-07D), chỉ dùng cột có trong ledger."""
    parsed_bot_id: UUID | None = None
    if bot_id and bot_id.strip():
        try:
            parsed_bot_id = UUID(bot_id)
        except ValueError as error:
            raise HTTPException(status_code=422, detail="bot_id phải là UUID hợp lệ.") from error

    try:
        report_scope = ReportScope(scope)
    except ValueError as error:
        raise HTTPException(status_code=422, detail="scope chỉ nhận bot hoặc workspace.") from error

    query = BotReportQuery(
        workspace_id=identity.principal.workspace_id,
        bot_id=parsed_bot_id,
        start=start,
        end=end,
        scope=report_scope,
    )
    service = _reporting_service(request)
    try:
        if report_scope is ReportScope.WORKSPACE:
            report = (await service.get_workspace_report(query, identity.principal)).as_dict()
        else:
            report = (await service.get_bot_report(query, identity.principal)).as_dict()
    except BotReportError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail={"code": error.code, "message": error.message},
        ) from error

    from trading_bot.domain.portfolio.report_analytics import (
        ReportFilterCriteria,
        filter_report_trades,
        filtered_report_hash,
        reconcile_filtered_totals,
    )

    parsed_weekday: int | None = None
    if weekday and weekday.strip():
        try:
            parsed_weekday = int(weekday.strip())
        except ValueError as error:
            raise HTTPException(
                status_code=422, detail="weekday phải trong khoảng 0..6."
            ) from error
        if not 0 <= parsed_weekday <= 6:
            raise HTTPException(status_code=422, detail="weekday phải trong khoảng 0..6.")

    criteria = ReportFilterCriteria(
        symbol=symbol,
        side=side,
        timeframe=timeframe,
        strategy=strategy,
        session_name=session_name,
        weekday=parsed_weekday,
    )
    raw_trades = report.get("trades", []) if isinstance(report, dict) else []
    trades = filter_report_trades(raw_trades, criteria)
    mtm_fn = getattr(service, "get_report_mfe_mae_mtm_benchmark", None)
    if callable(mtm_fn):
        raw_mtm = mtm_fn(
            query,
            identity.principal,
            trades=trades,
        )
        if inspect.isawaitable(raw_mtm):
            raw_mtm = await raw_mtm
        if isinstance(raw_mtm, dict) and "trade_excursions" in raw_mtm:
            ex_map = raw_mtm.get("trade_excursions", {})
            for trade in trades:
                if isinstance(trade, dict):
                    ex = ex_map.get(str(trade.get("trade_id", "")))
                    if ex is not None:
                        trade["mfe_pct"] = ex.get("mfe_pct")
                        trade["mae_pct"] = ex.get("mae_pct")
    export_totals = reconcile_filtered_totals(trades)
    export_hash = filtered_report_hash(
        source_report_hash=report.get("report_hash") if isinstance(report, dict) else None,
        criteria=criteria,
        filtered_totals=export_totals,
        trade_ids=[str(t.get("trade_id", "")) for t in trades if isinstance(t, dict)],
    )
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=REPORT_CSV_FIELDS)
    writer.writeheader()
    for trade in trades:
        if not isinstance(trade, dict):
            continue
        row = _report_csv_row(trade)
        writer.writerow({key: _sanitize_csv_cell(row.get(key, "")) for key in REPORT_CSV_FIELDS})

    filename = f"crypidian-report-{report_scope.value}.csv"
    headers = {
        "Cache-Control": "no-store",
        "Content-Disposition": f'attachment; filename="{filename}"',
        "X-Report-Scope": report_scope.value,
        "X-Report-Start": start.isoformat(),
        "X-Report-End": end.isoformat(),
        "X-Report-Version": (
            str(report.get("report_version", "")) if isinstance(report, dict) else ""
        ),
        "X-Report-Hash": export_hash,
        "X-Report-Source-Hash": (
            str(report.get("report_hash", ""))
            if isinstance(report, dict) and report.get("report_hash")
            else ""
        ),
    }
    if parsed_bot_id is not None:
        headers["X-Report-Bot-Id"] = str(parsed_bot_id)
    return Response(
        content=buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers=headers,
    )
