"""API opt-in Telegram signal-only; không tạo hoặc thao tác lệnh giao dịch."""

from datetime import timedelta
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from trading_bot.application.telegram_signal_subscription import TelegramSignalSubscriptionError
from trading_bot.application.telegram_signals import (
    ALL_NOTIFICATION_TYPES,
    TelegramDeliveryPolicy,
    TelegramSignalFilters,
)
from trading_bot.auth.bot_policy import BotPermission
from trading_bot.auth.route_policy import CsrfMode, bot_scoped_route
from trading_bot.auth.router import current_identity, require_csrf
from trading_bot.auth.service import AuthIdentity

router = APIRouter(prefix="/api/v1/telegram-signals", tags=["telegram signals"])


class TelegramSignalFilterPreference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbols: list[str] = Field(default_factory=list, max_length=100)
    timeframes: list[str] = Field(default_factory=list, max_length=100)
    directions: list[str] = Field(default_factory=list, max_length=100)
    strategy_ids: list[str] = Field(default_factory=list, max_length=100)
    setup_codes: list[str] = Field(default_factory=list, max_length=100)


class TelegramDeliveryPolicyPreference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cooldown_minutes: int = Field(default=90, ge=0, le=1440)
    max_per_hour: int = Field(default=6, ge=1, le=60)
    max_per_day: int = Field(default=24, ge=1, le=200)
    quiet_hours_start: str | None = None
    quiet_hours_end: str | None = None
    timezone_name: str = Field(default="Asia/Ho_Chi_Minh", min_length=1, max_length=64)
    notification_types: list[str] = Field(default_factory=lambda: list(ALL_NOTIFICATION_TYPES))

    def to_domain(self) -> TelegramDeliveryPolicy:
        """Chuyển payload API sang ``TelegramDeliveryPolicy`` và kiểm tra toàn vẹn tại domain."""
        return TelegramDeliveryPolicy(
            cooldown=timedelta(minutes=self.cooldown_minutes),
            max_per_hour=self.max_per_hour,
            max_per_day=self.max_per_day,
            quiet_hours_start=self.quiet_hours_start,
            quiet_hours_end=self.quiet_hours_end,
            timezone_name=self.timezone_name,
            notification_types=tuple(self.notification_types),
        )


class TelegramSignalPreference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    filters: TelegramSignalFilterPreference | None = None
    delivery_policy: TelegramDeliveryPolicyPreference | None = None

    @model_validator(mode="after")
    def require_preference_fields(self) -> TelegramSignalPreference:
        if not self.model_fields_set:
            raise ValueError("Cần chỉ định enabled, bộ lọc hoặc chính sách giao nhận.")
        if any(getattr(self, name) is None for name in self.model_fields_set):
            raise ValueError("Giá trị preference không được null.")
        return self


def _service(request: Request) -> Any:
    service = getattr(request.app.state, "telegram_signal_subscription_service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="Đăng ký tín hiệu Telegram chưa sẵn sàng.")
    return service


@router.put(
    "/{bot_id}/subscription",
    dependencies=[bot_scoped_route(BotPermission.READ, csrf=CsrfMode.HEADER)],
)
async def set_telegram_signal_subscription(
    bot_id: UUID,
    body: TelegramSignalPreference,
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(require_csrf)],
) -> dict[str, object]:
    """Cập nhật opt-in và allowlist nhận tín hiệu của thành viên hiện tại."""
    response.headers["Cache-Control"] = "no-store"
    try:
        service = _service(request)
        if body.filters is None and body.delivery_policy is None:
            state = await service.set_enabled(
                identity.principal, bot_id=bot_id, enabled=body.enabled
            )
        else:
            try:
                filters = (
                    TelegramSignalFilters(
                        **{
                            name: tuple(getattr(body.filters, name))
                            for name in (
                                "symbols",
                                "timeframes",
                                "directions",
                                "strategy_ids",
                                "setup_codes",
                            )
                        }
                    )
                    if body.filters is not None
                    else None
                )
                delivery_policy = (
                    body.delivery_policy.to_domain() if body.delivery_policy is not None else None
                )
            except ValueError as error:
                raise HTTPException(status_code=422, detail=str(error)) from error
            state = await service.update_preference(
                identity.principal,
                bot_id=bot_id,
                enabled=body.enabled,
                filters=filters,
                delivery_policy=delivery_policy,
            )
    except TelegramSignalSubscriptionError as error:
        message = str(error)
        status = 404 if "Không tìm thấy bot" in message else 409
        raise HTTPException(status_code=status, detail=message) from error
    return _state_payload(state)


@router.get(
    "/{bot_id}/subscription",
    dependencies=[bot_scoped_route(BotPermission.READ)],
)
async def get_telegram_signal_subscription(
    bot_id: UUID,
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
) -> dict[str, object]:
    """Đọc opt-in và allowlist của thành viên hiện tại, không đọc subscription khác."""
    response.headers["Cache-Control"] = "no-store"
    try:
        state = await _service(request).get_state(identity.principal, bot_id=bot_id)
    except TelegramSignalSubscriptionError as error:
        message = str(error)
        status = 404 if "Không tìm thấy bot" in message else 409
        raise HTTPException(status_code=status, detail=message) from error
    return _state_payload(state)


@router.get(
    "/{bot_id}/deliveries",
    dependencies=[bot_scoped_route(BotPermission.READ)],
)
async def get_telegram_signal_deliveries(
    bot_id: UUID,
    request: Request,
    response: Response,
    identity: Annotated[AuthIdentity, Depends(current_identity)],
    limit: int = 50,
) -> dict[str, object]:
    """Đọc trạng thái subscription và lịch sử delivery theo bot với quyền hiện hành."""
    from trading_bot.admin.telegram_delivery_service import (
        _empty_dashboard_payload,
        list_telegram_delivery_dashboard,
    )
    from trading_bot.application.outbox import UnitOfWork

    response.headers["Cache-Control"] = "no-store"
    # Đảm bảo bot tồn tại và thuộc quyền đọc của principal hiện tại.
    if getattr(request.app.state, "telegram_signal_subscription_service", None) is not None:
        try:
            await _service(request).get_state(identity.principal, bot_id=bot_id)
        except TelegramSignalSubscriptionError as error:
            message = str(error)
            status = 404 if "Không tìm thấy bot" in message else 409
            raise HTTPException(status_code=status, detail=message) from error

    sessions = getattr(request.app.state, "session_factory", None)
    if sessions is None:
        return _empty_dashboard_payload()
    async with UnitOfWork(sessions, workspace_id=identity.principal.workspace_id) as unit:
        return await list_telegram_delivery_dashboard(
            unit.session,
            workspace_id=identity.principal.workspace_id,
            bot_id=bot_id,
            limit=limit,
        )


def _state_payload(state: Any) -> dict[str, object]:
    delivery_policy = getattr(state, "delivery_policy", None)
    if delivery_policy is None:
        delivery_policy = TelegramDeliveryPolicy()
    return {
        "bot_id": str(state.bot_id),
        "enabled": state.enabled,
        "binding_linked": state.binding_linked,
        "filters": state.filters.as_dict(),
        "delivery_policy": delivery_policy.as_dict(),
    }
