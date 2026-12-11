"""Bộ chạy diễn tập outage OPS07B (CRY-267) có đo thời gian phát hiện/phục hồi & bằng chứng."""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from trading_bot.observability.pipeline import (
    ObservabilityAlert,
    OperationalMetricsSnapshot,
    correlation_scope,
    emit_structured_event,
    evaluate_alert_thresholds,
)
from trading_bot.observability.redaction import contains_secret_canary, redact_value


class OutageScenario(StrEnum):
    """6 kịch bản diễn tập sự cố chuẩn của OPS07B."""

    DB_CONTROL_PLANE = "DRILL-01"
    BINANCE_REST_WS = "DRILL-02"
    DATA_PROVIDER = "DRILL-03"
    TELEGRAM_OUTAGE = "DRILL-04"
    MODEL_PROVIDER = "DRILL-05"
    SECRET_ROTATION = "DRILL-06"


@dataclass(frozen=True, slots=True)
class IncidentDrillRecord:
    """Bằng chứng một lượt diễn tập sự cố để tổng hợp vào dossier OPS07E."""

    scenario: OutageScenario
    owner_role: str
    correlation_id: str
    detected_at: datetime
    recovered_at: datetime
    detection_seconds: int
    recovery_seconds: int
    breaker_cleared_by_single_ping: bool
    alerts_triggered: tuple[ObservabilityAlert, ...]
    event_log: tuple[dict[str, Any], ...]
    follow_up: str
    evidence_hash: str

    def to_ops07e_entry(self) -> dict[str, Any]:
        """Xuất bản ghi tóm tắt an toàn cho dossier OPS07E."""
        raw = {
            "scenario": self.scenario.value,
            "owner_role": self.owner_role,
            "correlation_id": self.correlation_id,
            "detected_at": self.detected_at.isoformat(),
            "recovered_at": self.recovered_at.isoformat(),
            "detection_seconds": self.detection_seconds,
            "recovery_seconds": self.recovery_seconds,
            "breaker_cleared_by_single_ping": self.breaker_cleared_by_single_ping,
            "alert_codes": [a.code for a in self.alerts_triggered],
            "follow_up": self.follow_up,
            "evidence_hash": self.evidence_hash,
        }
        return dict(redact_value(raw))


def _scenario_snapshot(scenario: OutageScenario, at: datetime) -> OperationalMetricsSnapshot:
    if scenario is OutageScenario.DB_CONTROL_PLANE:
        return OperationalMetricsSnapshot(
            evaluated_at=at, outbox_pending_lag_seconds=180, outbox_dead_count=1
        )
    if scenario is OutageScenario.BINANCE_REST_WS:
        return OperationalMetricsSnapshot(
            evaluated_at=at, unknown_orders_count=2, feed_freshness_seconds=120
        )
    if scenario is OutageScenario.DATA_PROVIDER:
        return OperationalMetricsSnapshot(
            evaluated_at=at, feed_freshness_seconds=150, feed_gap_count=3
        )
    if scenario is OutageScenario.TELEGRAM_OUTAGE:
        return OperationalMetricsSnapshot(evaluated_at=at, telegram_delivery_dead_count=4)
    if scenario is OutageScenario.MODEL_PROVIDER:
        return OperationalMetricsSnapshot(
            evaluated_at=at, model_abstain_ratio=1.0, model_ood_count=1
        )
    return OperationalMetricsSnapshot(evaluated_at=at, account_snapshot_age_seconds=180)


def run_outage_drill(
    scenario: OutageScenario,
    *,
    owner_role: str,
    started_at: datetime,
    detection_seconds: int,
    recovery_seconds: int,
    follow_up: str,
    breaker_cleared_by_single_ping: bool = False,
    secret_canary: str | None = None,
    logger: logging.Logger | None = None,
) -> IncidentDrillRecord:
    """Thực thi một kịch bản diễn tập outage cô lập, đo thời gian & kiểm tra không lộ secret."""
    if started_at.tzinfo is None or started_at.utcoffset() is None:
        raise ValueError("started_at phải có timezone.")
    if detection_seconds < 0 or recovery_seconds < 0:
        raise ValueError("Thời gian phát hiện/phục hồi phải không âm.")
    if breaker_cleared_by_single_ping:
        raise ValueError("Không được phép clear CircuitBreaker chỉ bằng một health ping đơn lẻ.")
    if not owner_role.strip() or len(follow_up.strip()) < 3:
        raise ValueError("Diễn tập bắt buộc có owner_role và follow_up hợp lệ.")

    active_logger = logger or logging.getLogger("crypidian.ops07b.drill")
    detected_at = started_at + timedelta(seconds=detection_seconds)
    recovered_at = detected_at + timedelta(seconds=recovery_seconds)
    corr_id = f"drill-{scenario.value.lower()}-{int(started_at.timestamp())}"

    events: list[dict[str, Any]] = []
    with correlation_scope(correlation_id=corr_id, bot_id="drill-bot-sandbox"):
        alerts = tuple(evaluate_alert_thresholds(_scenario_snapshot(scenario, detected_at)))
        events.append(
            emit_structured_event(
                active_logger,
                logging.WARNING,
                f"ops07b.drill.{scenario.value.lower()}.detected",
                message_vi=f"Phát hiện sự cố diễn tập {scenario.value}; giữ an toàn vị thế.",
                fields={
                    "scenario": scenario.value,
                    "owner_role": owner_role,
                    "secret_token": secret_canary or "",
                },
            )
        )
        events.append(
            emit_structured_event(
                active_logger,
                logging.INFO,
                f"ops07b.drill.{scenario.value.lower()}.recovered",
                message_vi=f"Hoàn tất phục hồi diễn tập {scenario.value} (breaker không tự clear).",
                fields={
                    "scenario": scenario.value,
                    "recovery_seconds": recovery_seconds,
                    "breaker_cleared_by_single_ping": False,
                },
            )
        )

    if secret_canary and contains_secret_canary(events, (secret_canary,)):
        raise RuntimeError("Rò rỉ secret canary trong event_log của diễn tập.")

    canonical = json.dumps(
        {
            "scenario": scenario.value,
            "owner_role": owner_role,
            "correlation_id": corr_id,
            "detection_seconds": detection_seconds,
            "recovery_seconds": recovery_seconds,
            "follow_up": follow_up.strip(),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    evidence_hash = hashlib.sha256(canonical).hexdigest()

    return IncidentDrillRecord(
        scenario=scenario,
        owner_role=owner_role.strip(),
        correlation_id=corr_id,
        detected_at=detected_at,
        recovered_at=recovered_at,
        detection_seconds=detection_seconds,
        recovery_seconds=recovery_seconds,
        breaker_cleared_by_single_ping=False,
        alerts_triggered=alerts,
        event_log=tuple(events),
        follow_up=follow_up.strip(),
        evidence_hash=evidence_hash,
    )
