"""Consumer outbox thông báo vận hành qua Telegram và truy vấn cảnh báo cho Admin Web (CRY-274)."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from trading_bot.adapters.database.models import (
    OutboxEvent,
    Workspace,
)
from trading_bot.application.outbox import UnitOfWork
from trading_bot.application.owner_notification_links import build_owner_notification_url
from trading_bot.application.owner_telegram_delivery import (
    OwnerDeliverySummary,
    OwnerNotificationDeliveryService,
)
from trading_bot.domain.events import SENSITIVE_PAYLOAD_KEYS, EventEnvelope
from trading_bot.ports.telegram import TelegramMessageSender

OPERATIONAL_ALERT_CONSUMER = "telegram_operational_alert_worker"

logger = logging.getLogger(__name__)

# Event set của dashboard CRY-274 trước WP-04F. API legacy giữ nguyên phạm vi cũ.
LEGACY_OPERATIONAL_ALERT_EVENT_TYPES: tuple[str, ...] = (
    "bot.paused",
    "bot.resumed",
    "bot.killed",
    "bot.kill_released",
    "bot.disabled",
    "bot.enabled",
    "workspace.flatten.confirmed",
    "workspace.flatten.failed",
    "account.foreign_activity.detected",
    "incident.foreign_activity.detected",
    "learning.incident.entry_hold.confirmed",
    "learning.incident.entry_hold.released",
    "ops.circuit_breaker.tripped",
    "ops.circuit_breaker.resumed",
)

# Danh sách các sự kiện vận hành cần đẩy cảnh báo tới người đã liên kết Telegram
# và hiển thị fallback trên Admin Web khi Telegram lỗi/dead-letter.
OPERATIONAL_ALERT_EVENT_TYPES: tuple[str, ...] = (
    "bot.paused",
    "bot.resumed",
    "bot.killed",
    "bot.kill_released",
    "bot.disabled",
    "bot.enabled",
    "workspace.flatten.confirmed",
    "workspace.flatten.failed",
    "account.foreign_activity.detected",
    "incident.foreign_activity.detected",
    "learning.incident.entry_hold.confirmed",
    "learning.incident.entry_hold.released",
    "ops.circuit_breaker.tripped",
    "ops.circuit_breaker.resumed",
    "settings.published",
    "settings.rolled_back",
    "risk.capacity_breach_after_tightening",
    "risk_appetite.published",
    "strategy_release.published",
    "strategy_release.retired",
    "watchlist.version_created",
    "approval.requested",
    "approval.approved",
    "approval.rejected",
    "approval.stale",
    "approval.consumed",
    "approval.cancelled",
    "approval.expired",
)

APPROVAL_HISTORY_ONLY_EVENT_TYPES = frozenset({"approval.cancelled", "approval.expired"})
TELEGRAM_PUSH_EVENT_TYPES: tuple[str, ...] = tuple(
    event_type
    for event_type in OPERATIONAL_ALERT_EVENT_TYPES
    if event_type not in APPROVAL_HISTORY_ONLY_EVENT_TYPES
)

_EVENT_TITLES_VI: dict[str, str] = {
    "bot.paused": "Tạm dừng bot",
    "bot.resumed": "Tiếp tục chạy bot",
    "bot.killed": "Kích hoạt Kill Switch",
    "bot.kill_released": "Giải phóng Kill Switch",
    "bot.disabled": "Tắt bot",
    "bot.enabled": "Bật bot",
    "workspace.flatten.confirmed": "Xác nhận đóng toàn bộ vị thế (Flatten)",
    "workspace.flatten.failed": "Đóng toàn bộ vị thế (Flatten) thất bại",
    "account.foreign_activity.detected": "Phát hiện hoạt động lạ trên tài khoản",
    "incident.foreign_activity.detected": "Sự cố hoạt động lạ trên tài khoản",
    "learning.incident.entry_hold.confirmed": "Chặn mở vị thế do sự cố học máy",
    "learning.incident.entry_hold.released": "Gỡ chặn mở vị thế sau sự cố học máy",
    "ops.circuit_breaker.tripped": "Cầu dao rủi ro kích hoạt",
    "ops.circuit_breaker.resumed": "Cầu dao rủi ro đã khôi phục",
    "settings.published": "Công bố cấu hình workspace",
    "settings.rolled_back": "Hoàn tác cấu hình workspace",
    "risk.capacity_breach_after_tightening": "Vượt ngưỡng rủi ro sau khi siết giới hạn",
    "risk_appetite.published": "Cập nhật khẩu vị rủi ro có hiệu lực",
    "strategy_release.published": "Công bố phiên bản chiến lược",
    "strategy_release.retired": "Thu hồi phiên bản chiến lược",
    "watchlist.version_created": "Cập nhật danh sách cặp giao dịch (Universe)",
    "approval.requested": "Yêu cầu phê duyệt mới",
    "approval.approved": "Yêu cầu đã được phê duyệt",
    "approval.rejected": "Yêu cầu đã bị từ chối",
    "approval.stale": "Yêu cầu phê duyệt đã lỗi thời",
    "approval.consumed": "Yêu cầu phê duyệt đã được sử dụng",
    "approval.cancelled": "Yêu cầu phê duyệt đã được hủy",
    "approval.expired": "Yêu cầu phê duyệt đã hết hạn",
}

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._\-+/=]{8,}\b", re.IGNORECASE),
    re.compile(
        r"(?i)\b(api[_-]?key|api[_-]?secret|secret[_-]?key|password|passwd|bot[_-]?token|"
        r"access[_-]?token|refresh[_-]?token|private[_-]?key)\s*[:=]\s*\S+"
    ),
)
_REDACTED = "[ĐÃ ẨN BÍ MẬT]"
_LINK_REDACTED = "[LIÊN KẾT ĐÃ ẨN]"
_RESERVED_ALERT_PAYLOAD_KEYS = frozenset({"workspaceid", "reason", "reasoncode"})
_SENSITIVE_ALERT_PAYLOAD_SUFFIXES = (
    "apikey",
    "apisecret",
    "authorization",
    "chatid",
    "credential",
    "credentials",
    "password",
    "privatekey",
    "secret",
    "telegramuserid",
    "token",
)
_EXTERNAL_LINK_PATTERN = re.compile(
    r"(?:\b(?:https?|ftp|tg)://[^\s<>{}]+|\bwww\.[^\s<>{}]+|"
    r"(?<![@\w.-])(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}"
    r"(?::\d{1,5})?(?:/[^\s<>{}]*)?)",
    re.IGNORECASE,
)


# Sender dùng chung cổng TelegramMessageSender (TelegramBotApiSender/ThrottledTelegramSender);
# consumer chỉ gọi send_message nhưng nhận đủ cổng để bind_topic hoạt động đúng kiểu.
TelegramAlertSender = TelegramMessageSender


@dataclass(frozen=True, slots=True)
class OperationalAlertMessage:
    """Thông điệp cảnh báo vận hành tiếng Việt đã làm sạch bí mật."""

    event_id: UUID
    event_type: str
    mode: str
    workspace_label: str
    reason: str
    admin_link: str
    text_vi: str


@dataclass(frozen=True, slots=True)
class OperationalAlertView:
    """Bản ghi cảnh báo vận hành đọc từ outbox để hiển thị trên Admin Web kể cả khi Telegram lỗi."""

    event_id: UUID
    event_type: str
    title_vi: str
    status: str
    attempts: int
    last_error_code: str | None
    mode: str
    reason: str
    admin_link: str
    created_at: datetime
    available_at: datetime
    completed_at: datetime | None


@dataclass(frozen=True, slots=True)
class OperationalAlertDispatchSummary:
    """Kết quả API tương thích CRY-274; bộ đếm là delivery theo Owner, không theo event."""

    claimed: int
    delivered: int
    skipped_duplicate: int
    retried: int
    dead_lettered: int


class _AlertEvent(Protocol):
    @property
    def id(self) -> UUID: ...

    @property
    def event_type(self) -> str: ...

    @property
    def payload(self) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class _LegacyAlertEvent:
    id: UUID
    event_type: str
    payload: dict[str, Any]


def enqueue_operational_alert(
    uow: UnitOfWork,
    *,
    event_type: str,
    aggregate_type: str,
    aggregate_id: UUID,
    occurred_at: datetime,
    correlation_id: UUID,
    idempotency_key: str,
    reason: str,
    reason_code: str | None = None,
    extra_payload: Mapping[str, Any] | None = None,
) -> None:
    """Ghi sự kiện cảnh báo vận hành vào outbox CÙNG transaction với thao tác (CRY-274).

    Chỉ gọi khi thao tác thực sự đổi trạng thái; idempotency_key theo revision/event nên
    update lặp (noop) không tạo thêm sự kiện. Payload không chứa secret; tin Telegram được
    che bí mật thêm lần nữa lúc format.
    """
    if event_type not in OPERATIONAL_ALERT_EVENT_TYPES:
        raise ValueError(f"Loại sự kiện vận hành không hỗ trợ: {event_type}")
    payload: dict[str, Any] = {
        "workspace_id": str(uow.workspace_id),
        "reason": sanitize_alert_text(reason),
    }
    if reason_code is not None:
        payload["reason_code"] = reason_code
    if extra_payload is not None:
        for key, value in extra_payload.items():
            if not isinstance(key, str):
                continue
            normalized_key = re.sub(r"[^a-z0-9]", "", key.casefold())
            if (
                normalized_key in _RESERVED_ALERT_PAYLOAD_KEYS
                or normalized_key in SENSITIVE_PAYLOAD_KEYS
                or normalized_key.endswith(_SENSITIVE_ALERT_PAYLOAD_SUFFIXES)
            ):
                continue
            payload[key] = _sanitize_alert_payload_value(value)
    uow.enqueue(
        EventEnvelope(
            event_type=event_type,
            workspace_id=uow.workspace_id,
            aggregate_type=aggregate_type,
            aggregate_id=aggregate_id,
            occurred_at=occurred_at,
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            schema_version=1,
            payload=payload,
        )
    )


def enqueue_approval_notification(
    event_sink: Any,
    *,
    workspace_id: UUID,
    event_type: str,
    approval_id: UUID,
    action: str,
    environment: str,
    subject_type: str,
    subject_id: UUID,
    previous_status: str | None,
    status: str,
    occurred_at: datetime,
    correlation_id: UUID,
    reason: str,
) -> None:
    """Ghi chuyển trạng thái approval vào transaction hiện hành, không kèm diff/hash."""
    if event_type not in OPERATIONAL_ALERT_EVENT_TYPES or not event_type.startswith("approval."):
        raise ValueError(f"Loại sự kiện approval không hỗ trợ: {event_type}")
    transition_revision = f"{previous_status or 'NONE'}:{status}"
    envelope = EventEnvelope(
        event_type=event_type,
        workspace_id=workspace_id,
        aggregate_type="approval_request",
        aggregate_id=approval_id,
        occurred_at=occurred_at,
        correlation_id=correlation_id,
        idempotency_key=f"owner-approval:{approval_id}:{transition_revision}",
        schema_version=1,
        payload={
            "workspace_id": str(workspace_id),
            "approval_id": str(approval_id),
            "action": action,
            "environment": environment,
            "subject_type": subject_type,
            "subject_id": str(subject_id),
            "previous_status": previous_status,
            "status": status,
            "transition_revision": transition_revision,
            "reason": sanitize_alert_text(reason),
        },
    )
    enqueue = getattr(event_sink, "enqueue", None)
    if callable(enqueue):
        if getattr(event_sink, "workspace_id", workspace_id) != workspace_id:
            raise ValueError("Sự kiện approval phải thuộc workspace của UnitOfWork")
        enqueue(envelope)
        return
    if isinstance(event_sink, AsyncSession) or callable(getattr(event_sink, "add", None)):
        event_sink.add(
            OutboxEvent(
                id=envelope.event_id,
                workspace_id=envelope.workspace_id,
                event_type=envelope.event_type,
                aggregate_type=envelope.aggregate_type,
                aggregate_id=envelope.aggregate_id,
                occurred_at=envelope.occurred_at,
                correlation_id=envelope.correlation_id,
                idempotency_key=envelope.idempotency_key,
                schema_version=envelope.schema_version,
                payload=dict(envelope.payload),
            )
        )
        return
    raise TypeError("Approval notification cần UnitOfWork hoặc AsyncSession")


def _validate_telegram_push_event_types(event_types: Sequence[str]) -> tuple[str, ...]:
    """Chặn caller mở rộng danh sách gửi để không đẩy event chỉ dành cho history."""
    requested = tuple(dict.fromkeys(event_types))
    unsupported = set(requested) - set(TELEGRAM_PUSH_EVENT_TYPES)
    if unsupported:
        raise ValueError(
            "Event không nằm trong allowlist Telegram push: " + ", ".join(sorted(unsupported))
        )
    return requested


def sanitize_alert_text(value: str) -> str:
    """Che secret và liên kết do người dùng cung cấp khỏi nội dung notification."""
    cleaned = value.strip()
    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub(_REDACTED, cleaned)
    return _EXTERNAL_LINK_PATTERN.sub(_LINK_REDACTED, cleaned)


def _sanitize_alert_payload_value(value: Any) -> Any:
    """Làm sạch giá trị JSON lồng nhau trước khi ghi outbox, không làm mất kiểu scalar."""
    if isinstance(value, str):
        return sanitize_alert_text(value)
    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        for key, nested in value.items():
            if not isinstance(key, str):
                continue
            normalized_key = re.sub(r"[^a-z0-9]", "", key.casefold())
            if (
                normalized_key in _RESERVED_ALERT_PAYLOAD_KEYS
                or normalized_key in SENSITIVE_PAYLOAD_KEYS
                or normalized_key.endswith(_SENSITIVE_ALERT_PAYLOAD_SUFFIXES)
            ):
                continue
            sanitized[key] = _sanitize_alert_payload_value(nested)
        return sanitized
    if isinstance(value, list | tuple):
        return [_sanitize_alert_payload_value(nested) for nested in value]
    if isinstance(value, UUID):
        return str(value)
    if value is None or isinstance(value, bool | int | float):
        return value
    return value


def _admin_link_for_event(event: _AlertEvent, *, admin_base_url: str) -> str:
    base = admin_base_url.rstrip("/")
    payload = event.payload if isinstance(event.payload, dict) else {}
    bot_id = payload.get("bot_id")
    if event.event_type.startswith("bot.") and isinstance(bot_id, str) and bot_id.strip():
        return f"{base}/admin/bots/{bot_id.strip()}"
    if event.event_type.startswith("workspace.flatten."):
        return f"{base}/admin/flatten"
    if event.event_type.startswith("ops.circuit_breaker."):
        return f"{base}/admin/live"
    if event.event_type.startswith("settings."):
        return f"{base}/admin/settings"
    if event.event_type.startswith(("risk_appetite.", "risk.capacity_")):
        return f"{base}/admin/risk-appetite"
    if event.event_type.startswith("strategy_release."):
        return f"{base}/admin/strategy-releases"
    if event.event_type.startswith("watchlist."):
        return f"{base}/admin/watchlist"
    if event.event_type.startswith("approval."):
        return f"{base}/admin/notifications/{event.id}"
    return f"{base}/admin/incidents"


def _extract_reason(payload: dict[str, Any]) -> str:
    for key in ("reason", "detail", "detail_vi", "resolution_reason", "summary", "error_code"):
        raw = payload.get(key)
        if isinstance(raw, str) and raw.strip():
            return sanitize_alert_text(raw)
    reasons = payload.get("reasons")
    if isinstance(reasons, (list, tuple)) and reasons:
        joined = ", ".join(str(item) for item in reasons if str(item).strip())
        if joined.strip():
            return sanitize_alert_text(joined)
    return "Không ghi lý do chi tiết."


def format_operational_alert_vi(
    event: _AlertEvent,
    *,
    mode: str = "PAPER",
    workspace_label: str,
    admin_base_url: str = "",
    owner_notification_link: bool = False,
    allowed_hosts: Sequence[str] = (),
) -> OperationalAlertMessage:
    """Dựng tin cảnh báo vận hành tiếng Việt nêu rõ mode/workspace/lý do/link, không chứa secret."""
    payload = event.payload if isinstance(event.payload, dict) else {}
    effective_mode = str(payload.get("mode") or mode or "PAPER").upper()
    title = _EVENT_TITLES_VI.get(event.event_type, f"Sự kiện vận hành ({event.event_type})")
    reason = _extract_reason(payload)
    link = (
        build_owner_notification_url(
            event.id,
            admin_base_url=admin_base_url,
            allowed_hosts=allowed_hosts,
        )
        if owner_notification_link
        else _admin_link_for_event(event, admin_base_url=admin_base_url)
    ) or ""
    safe_workspace = sanitize_alert_text(workspace_label)
    lines = [
        f"[CẢNH BÁO VẬN HÀNH · {effective_mode}] {title}",
        f"Workspace: {safe_workspace}",
        f"Mã sự kiện: {event.id}",
        f"Lý do: {reason}",
    ]
    if link:
        lines.append(f"Xem trên Admin Web: {link}")
    return OperationalAlertMessage(
        event_id=event.id,
        event_type=event.event_type,
        mode=effective_mode,
        workspace_label=safe_workspace,
        reason=reason,
        admin_link=link,
        text_vi="\n".join(lines),
    )


async def list_operational_alerts(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    include_delivered: bool = True,
    limit: int = 50,
    admin_base_url: str = "",
) -> tuple[OperationalAlertView, ...]:
    """Liệt kê cảnh báo vận hành từ outbox (ưu tiên PENDING/PROCESSING/DEAD) cho Admin Web."""
    # Workspace label/mode vẫn đọc qua cột allowlist của Admin Web.
    workspace_row = (
        await session.execute(
            select(Workspace.name, Workspace.mode).where(Workspace.id == workspace_id)
        )
    ).one_or_none()
    mode = workspace_row.mode if workspace_row is not None else "PAPER"
    workspace_label = workspace_row.name if workspace_row is not None else str(workspace_id)
    # Projection PostgreSQL trả đúng dữ liệu dashboard CRY-274, lọc 14 event cũ
    # theo workspace transaction-local và không đưa raw payload ra khỏi DB.
    rows = (
        (
            await session.execute(
                text(
                    "SELECT event_id, event_type, mode, bot_id, reason, status, attempts, "
                    "last_error_code, created_at, available_at, completed_at "
                    "FROM public.wp04f_legacy_operational_alerts("
                    ":workspace_id, :include_delivered, :max_rows)"
                ),
                {
                    "workspace_id": workspace_id,
                    "include_delivered": include_delivered,
                    "max_rows": limit,
                },
            )
        )
        .mappings()
        .all()
    )
    views: list[OperationalAlertView] = []
    for row in rows:
        projected_event = _LegacyAlertEvent(
            id=row["event_id"],
            event_type=row["event_type"],
            payload={
                key: value
                for key, value in {
                    "reason": row["reason"],
                    "mode": row["mode"],
                    "bot_id": row["bot_id"],
                }.items()
                if value is not None
            },
        )
        formatted = format_operational_alert_vi(
            projected_event,
            mode=mode,
            workspace_label=workspace_label,
            admin_base_url=admin_base_url,
        )
        views.append(
            OperationalAlertView(
                event_id=row["event_id"],
                event_type=row["event_type"],
                title_vi=_EVENT_TITLES_VI.get(row["event_type"], row["event_type"]),
                status=row["status"],
                attempts=row["attempts"],
                last_error_code=row["last_error_code"],
                mode=formatted.mode,
                reason=formatted.reason,
                admin_link=formatted.admin_link,
                created_at=row["created_at"],
                available_at=row["available_at"],
                completed_at=row["completed_at"],
            )
        )
    return tuple(views)


class OperationalAlertOutboxConsumer:
    """Consumer outbox → Telegram cho sự kiện vận hành: backoff hữu hạn, idempotent, chịu lỗi."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        sender: TelegramAlertSender,
        workspace_id: UUID,
        worker_id: str = OPERATIONAL_ALERT_CONSUMER,
        consumer_name: str = OPERATIONAL_ALERT_CONSUMER,
        admin_base_url: str = "",
        admin_allowed_hosts: Sequence[str] = (),
        lease_duration: timedelta = timedelta(seconds=60),
        max_attempts: int = 5,
        base_delay_seconds: int = 5,
        max_delay_seconds: int = 300,
        tick_seconds: float = 5.0,
        now_provider: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if not 0.1 <= tick_seconds <= 300:
            raise ValueError("tick_seconds phải trong khoảng 0.1..300")
        self._sessions = sessions
        self._sender = sender
        self._workspace_id = workspace_id
        self._worker_id = worker_id
        self._consumer_name = consumer_name
        self._admin_base_url = admin_base_url
        self._admin_allowed_hosts = tuple(admin_allowed_hosts)
        self._lease_duration = lease_duration
        self._max_attempts = max_attempts
        self._base_delay_seconds = base_delay_seconds
        self._max_delay_seconds = max_delay_seconds
        self._tick_seconds = tick_seconds
        self._now = now_provider
        self.last_tick_succeeded = False
        self.last_tick_at: datetime | None = None
        self.last_error_code: str | None = None

    async def run(self, stopping: asyncio.Event) -> None:
        """Chạy tick đến khi lifespan yêu cầu dừng; lỗi tick sẽ thử lại ở chu kỳ sau."""
        while not stopping.is_set():
            try:
                await self.tick()
                self.last_tick_succeeded = True
                self.last_tick_at = self._now()
                self.last_error_code = None
            except Exception as exc:  # noqa: BLE001 - worker không được chết vì 1 tick lỗi
                self.last_tick_succeeded = False
                self.last_error_code = type(exc).__name__
                logger.warning("Operational alert worker tick lỗi; code=%s", self.last_error_code)
            try:
                await asyncio.wait_for(stopping.wait(), timeout=self._tick_seconds)
            except TimeoutError:
                continue

    async def tick(self) -> OwnerDeliverySummary:
        """Một lượt fan-out Owner trong workspace đã cấu hình của worker."""
        return await self.process_owner_deliveries_once(workspace_id=self._workspace_id)

    async def process_owner_deliveries_once(
        self,
        *,
        workspace_id: UUID | None = None,
        limit: int = 20,
        event_types: Sequence[str] = TELEGRAM_PUSH_EVENT_TYPES,
    ) -> OwnerDeliverySummary:
        """Fan-out theo recipient snapshot và gửi at-least-once độc lập từng Owner (WP-04F)."""
        target_ws = self._workspace_id if workspace_id is None else workspace_id
        if target_ws != self._workspace_id:
            raise ValueError("workspace phải trùng workspace đã cấu hình cho consumer")
        push_event_types = _validate_telegram_push_event_types(event_types)
        service = OwnerNotificationDeliveryService(
            self._sessions,
            sender=self._sender,
            formatter=lambda ev, mode, label, base_url: (
                format_operational_alert_vi(
                    ev,
                    mode=mode,
                    workspace_label=label,
                    admin_base_url=base_url,
                    owner_notification_link=True,
                    allowed_hosts=self._admin_allowed_hosts,
                ).text_vi
            ),
            worker_id=self._worker_id,
            consumer_name=self._consumer_name,
            admin_base_url=self._admin_base_url,
            lease_duration=self._lease_duration,
            max_attempts=self._max_attempts,
            base_delay_seconds=self._base_delay_seconds,
            max_delay_seconds=self._max_delay_seconds,
            now_provider=self._now,
        )
        return await service.process_workspace_once(
            workspace_id=target_ws,
            event_types=push_event_types,
            limit=limit,
        )

    async def process_once(
        self,
        *,
        workspace_id: UUID | None = None,
        limit: int = 20,
        event_types: Sequence[str] = TELEGRAM_PUSH_EVENT_TYPES,
    ) -> OperationalAlertDispatchSummary:
        """Giữ API tương thích nhưng chỉ gửi qua delivery riêng cho từng Owner."""
        result = await self.process_owner_deliveries_once(
            workspace_id=workspace_id,
            limit=limit,
            event_types=event_types,
        )
        return OperationalAlertDispatchSummary(
            claimed=result.claimed,
            delivered=result.sent,
            skipped_duplicate=0,
            retried=result.retried,
            dead_lettered=result.dead_lettered,
        )


__all__ = [
    "OPERATIONAL_ALERT_CONSUMER",
    "enqueue_operational_alert",
    "OPERATIONAL_ALERT_EVENT_TYPES",
    "OperationalAlertDispatchSummary",
    "OperationalAlertMessage",
    "OperationalAlertOutboxConsumer",
    "OperationalAlertView",
    "TelegramAlertSender",
    "format_operational_alert_vi",
    "list_operational_alerts",
    "sanitize_alert_text",
]
