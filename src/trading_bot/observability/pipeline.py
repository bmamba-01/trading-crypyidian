"""Đường ống quan sát vận hành (OPS07A / CRY-264): correlation, metrics ít nhãn, log & retention."""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import uuid4

from trading_bot.observability.redaction import redact_log_record, redact_value


class AlertSeverity(StrEnum):
    """Mức độ cảnh báo vận hành OPS07A."""

    INFO = "INFO"
    WARN = "WARN"
    CRITICAL = "CRITICAL"


class DataRetentionClass(StrEnum):
    """Phân lớp dữ liệu và chính sách lưu trữ (không bao giờ xóa sổ cái giao dịch/audit)."""

    RAW_MARKET_CACHE = "RAW_MARKET_CACHE"
    OUTBOX_DELIVERED = "OUTBOX_DELIVERED"
    TELEMETRY_METRICS = "TELEMETRY_METRICS"
    SECURITY_AUDIT_LEDGER = "SECURITY_AUDIT_LEDGER"
    TRADE_EXECUTION_LEDGER = "TRADE_EXECUTION_LEDGER"


# Số ngày lưu trữ tối thiểu theo lớp dữ liệu; None = giữ vĩnh viễn (không tự động xóa).
DATA_CLASS_RETENTION_DAYS: dict[DataRetentionClass, int | None] = {
    DataRetentionClass.RAW_MARKET_CACHE: 90,
    DataRetentionClass.OUTBOX_DELIVERED: 30,
    DataRetentionClass.TELEMETRY_METRICS: 90,
    DataRetentionClass.SECURITY_AUDIT_LEDGER: None,
    DataRetentionClass.TRADE_EXECUTION_LEDGER: None,
}

# Danh sách nhãn metric cho phép nhằm tránh bùng nổ cardinality (không chứa ID/symbol thô).
ALLOWED_METRIC_LABELS: frozenset[str] = frozenset(
    {"service", "environment", "mode", "status", "channel"}
)


@dataclass(frozen=True, slots=True)
class CorrelationContext:
    """Ngữ cảnh tương quan xuyên suốt decision → plan → intent → order → fill → trade."""

    correlation_id: str
    workspace_id: str | None = None
    bot_id: str | None = None
    decision_id: str | None = None
    candidate_id: str | None = None
    plan_id: str | None = None
    intent_id: str | None = None
    order_id: str | None = None
    fill_id: str | None = None
    trade_id: str | None = None

    def to_dict(self) -> dict[str, str]:
        """Trả về các trường tương quan khác rỗng."""
        raw = {
            "correlation_id": self.correlation_id,
            "workspace_id": self.workspace_id,
            "bot_id": self.bot_id,
            "decision_id": self.decision_id,
            "candidate_id": self.candidate_id,
            "plan_id": self.plan_id,
            "intent_id": self.intent_id,
            "order_id": self.order_id,
            "fill_id": self.fill_id,
            "trade_id": self.trade_id,
        }
        return {k: v for k, v in raw.items() if v}


_CORRELATION_VAR: ContextVar[CorrelationContext | None] = ContextVar(
    "crypidian_correlation_ctx", default=None
)


def current_correlation_context() -> CorrelationContext | None:
    """Đọc ngữ cảnh tương quan hiện tại trong coroutine/thread."""
    return _CORRELATION_VAR.get()


@contextmanager
def correlation_scope(
    *,
    correlation_id: str | None = None,
    workspace_id: str | None = None,
    bot_id: str | None = None,
    decision_id: str | None = None,
    candidate_id: str | None = None,
    plan_id: str | None = None,
    intent_id: str | None = None,
    order_id: str | None = None,
    fill_id: str | None = None,
    trade_id: str | None = None,
) -> Iterator[CorrelationContext]:
    """Kế thừa và mở rộng ngữ cảnh tương quan theo từng chặng xử lý."""
    parent = _CORRELATION_VAR.get()
    if parent is None:
        ctx = CorrelationContext(
            correlation_id=correlation_id or str(uuid4()),
            workspace_id=workspace_id,
            bot_id=bot_id,
            decision_id=decision_id,
            candidate_id=candidate_id,
            plan_id=plan_id,
            intent_id=intent_id,
            order_id=order_id,
            fill_id=fill_id,
            trade_id=trade_id,
        )
    else:
        ctx = replace(
            parent,
            correlation_id=correlation_id or parent.correlation_id,
            workspace_id=workspace_id if workspace_id is not None else parent.workspace_id,
            bot_id=bot_id if bot_id is not None else parent.bot_id,
            decision_id=decision_id if decision_id is not None else parent.decision_id,
            candidate_id=candidate_id if candidate_id is not None else parent.candidate_id,
            plan_id=plan_id if plan_id is not None else parent.plan_id,
            intent_id=intent_id if intent_id is not None else parent.intent_id,
            order_id=order_id if order_id is not None else parent.order_id,
            fill_id=fill_id if fill_id is not None else parent.fill_id,
            trade_id=trade_id if trade_id is not None else parent.trade_id,
        )
    token = _CORRELATION_VAR.set(ctx)
    try:
        yield ctx
    finally:
        _CORRELATION_VAR.reset(token)


def emit_structured_event(
    logger: logging.Logger,
    level: int,
    event_name: str,
    *,
    message_vi: str = "",
    fields: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Ghi log sự kiện có cấu trúc (tên tiếng Anh, thông điệp Việt, che bí mật & correlation)."""
    ctx = current_correlation_context()
    merged: dict[str, Any] = dict(fields or {})
    if ctx is not None:
        merged.update(ctx.to_dict())
    if message_vi:
        merged["message_vi"] = message_vi
    merged["level"] = logging.getLevelName(level)
    record = redact_log_record(
        event_name,
        merged,
        correlation_id=ctx.correlation_id if ctx is not None else None,
    )
    logger.log(level, "%s", record["event"], extra={"structured_event": record})
    return record


def sanitize_metric_labels(labels: Mapping[str, str] | None) -> tuple[tuple[str, str], ...]:
    """Lọc nhãn metric theo danh sách cho phép và che giá trị nhạy cảm để tránh bùng cardinality."""
    if not labels:
        return ()
    cleaned: list[tuple[str, str]] = []
    for key in sorted(labels):
        if key not in ALLOWED_METRIC_LABELS:
            continue
        val = str(redact_value(labels[key], key_hint=key))[:48]
        cleaned.append((key, val))
    return tuple(cleaned)


@dataclass(slots=True)
class OperationalMetricsRegistry:
    """Bộ đếm/gauge nội bộ với nhãn bị giới hạn chặt chẽ."""

    _gauges: dict[tuple[str, tuple[tuple[str, str], ...]], float] = field(default_factory=dict)
    _counters: dict[tuple[str, tuple[tuple[str, str], ...]], int] = field(default_factory=dict)

    def set_gauge(
        self, name: str, value: float, *, labels: Mapping[str, str] | None = None
    ) -> None:
        key = (name, sanitize_metric_labels(labels))
        self._gauges[key] = float(value)

    def inc_counter(
        self, name: str, amount: int = 1, *, labels: Mapping[str, str] | None = None
    ) -> None:
        key = (name, sanitize_metric_labels(labels))
        self._counters[key] = self._counters.get(key, 0) + amount

    def get_gauge(self, name: str, *, labels: Mapping[str, str] | None = None) -> float | None:
        return self._gauges.get((name, sanitize_metric_labels(labels)))

    def get_counter(self, name: str, *, labels: Mapping[str, str] | None = None) -> int:
        return self._counters.get((name, sanitize_metric_labels(labels)), 0)


@dataclass(frozen=True, slots=True)
class OperationalMetricsSnapshot:
    """Ảnh chụp 10 nhóm chỉ số vận hành OPS07A tại một thời điểm."""

    evaluated_at: datetime
    feed_freshness_seconds: int = 0
    feed_gap_count: int = 0
    outbox_pending_lag_seconds: int = 0
    outbox_dead_count: int = 0
    unknown_orders_count: int = 0
    unprotected_exposure_count: int = 0
    account_snapshot_age_seconds: int = 0
    risk_utilization_ratio: float = 0.0
    api_error_count: int = 0
    model_abstain_ratio: float = 0.0
    model_ood_count: int = 0
    drift_alert_count: int = 0
    telegram_delivery_dead_count: int = 0


@dataclass(frozen=True, slots=True)
class ObservabilityAlert:
    """Cảnh báo sinh từ ngưỡng metrics, luôn truy vết được về correlation_id và entity."""

    code: str
    severity: AlertSeverity
    message_vi: str
    correlation_id: str | None
    entity_refs: dict[str, str]
    occurred_at: datetime


def evaluate_alert_thresholds(
    snapshot: OperationalMetricsSnapshot,
    *,
    feed_stale_warn_seconds: int = 90,
    outbox_lag_warn_seconds: int = 60,
    snapshot_age_warn_seconds: int = 120,
) -> list[ObservabilityAlert]:
    """Đánh giá ngưỡng cảnh báo OPS07A và gắn correlation_id hiện hành vào từng alert."""
    ctx = current_correlation_context()
    corr_id = ctx.correlation_id if ctx is not None else None
    refs = ctx.to_dict() if ctx is not None else {}
    now = snapshot.evaluated_at.astimezone(UTC)
    alerts: list[ObservabilityAlert] = []

    if snapshot.unprotected_exposure_count > 0:
        alerts.append(
            ObservabilityAlert(
                code="UNPROTECTED_EXPOSURE",
                severity=AlertSeverity.CRITICAL,
                message_vi=(
                    f"Có {snapshot.unprotected_exposure_count} vị thế mở chưa có stop bảo vệ."
                ),
                correlation_id=corr_id,
                entity_refs=refs,
                occurred_at=now,
            )
        )
    if snapshot.unknown_orders_count > 0:
        alerts.append(
            ObservabilityAlert(
                code="UNKNOWN_ORDERS_PRESENT",
                severity=AlertSeverity.CRITICAL,
                message_vi=(
                    f"Còn {snapshot.unknown_orders_count} lệnh trạng thái UNKNOWN cần đối soát."
                ),
                correlation_id=corr_id,
                entity_refs=refs,
                occurred_at=now,
            )
        )
    if snapshot.feed_freshness_seconds > feed_stale_warn_seconds or snapshot.feed_gap_count > 0:
        alerts.append(
            ObservabilityAlert(
                code="FEED_DEGRADED",
                severity=AlertSeverity.WARN,
                message_vi=(
                    f"Nguồn giá trễ {snapshot.feed_freshness_seconds}s "
                    f"(gap={snapshot.feed_gap_count})."
                ),
                correlation_id=corr_id,
                entity_refs=refs,
                occurred_at=now,
            )
        )
    if (
        snapshot.outbox_pending_lag_seconds > outbox_lag_warn_seconds
        or snapshot.outbox_dead_count > 0
    ):
        alerts.append(
            ObservabilityAlert(
                code="OUTBOX_BACKLOG_OR_DEAD",
                severity=AlertSeverity.WARN
                if snapshot.outbox_dead_count == 0
                else AlertSeverity.CRITICAL,
                message_vi=(
                    f"Outbox lag {snapshot.outbox_pending_lag_seconds}s, "
                    f"dead={snapshot.outbox_dead_count}."
                ),
                correlation_id=corr_id,
                entity_refs=refs,
                occurred_at=now,
            )
        )
    if snapshot.account_snapshot_age_seconds > snapshot_age_warn_seconds:
        alerts.append(
            ObservabilityAlert(
                code="ACCOUNT_SNAPSHOT_STALE",
                severity=AlertSeverity.WARN,
                message_vi=f"Ảnh chụp tài khoản đã cũ {snapshot.account_snapshot_age_seconds}s.",
                correlation_id=corr_id,
                entity_refs=refs,
                occurred_at=now,
            )
        )
    if snapshot.drift_alert_count > 0 or snapshot.model_ood_count > 0:
        alerts.append(
            ObservabilityAlert(
                code="MODEL_DRIFT_OR_OOD",
                severity=AlertSeverity.WARN,
                message_vi=(
                    f"Cảnh báo mô hình: drift={snapshot.drift_alert_count}, "
                    f"ood={snapshot.model_ood_count}."
                ),
                correlation_id=corr_id,
                entity_refs=refs,
                occurred_at=now,
            )
        )
    if snapshot.telegram_delivery_dead_count > 0:
        alerts.append(
            ObservabilityAlert(
                code="TELEGRAM_DELIVERY_DEAD",
                severity=AlertSeverity.WARN,
                message_vi=f"Có {snapshot.telegram_delivery_dead_count} thông báo Telegram DEAD.",
                correlation_id=corr_id,
                entity_refs=refs,
                occurred_at=now,
            )
        )
    return alerts
