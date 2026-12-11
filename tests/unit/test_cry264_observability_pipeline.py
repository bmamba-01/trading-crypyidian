"""Kiểm thử CRY-264 (OPS07A): correlation xuyên chặng, metrics ít nhãn, redaction canary & alert."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from trading_bot.observability.pipeline import (
    DATA_CLASS_RETENTION_DAYS,
    AlertSeverity,
    DataRetentionClass,
    OperationalMetricsRegistry,
    OperationalMetricsSnapshot,
    correlation_scope,
    current_correlation_context,
    emit_structured_event,
    evaluate_alert_thresholds,
    sanitize_metric_labels,
)
from trading_bot.observability.redaction import contains_secret_canary


def test_correlation_propagates_across_trading_stages_and_alerts() -> None:
    """Correlation ID và entity IDs xuyên suốt decision → intent → order → fill → trade → alert."""
    logger = logging.getLogger("crypidian.test.ops07a")
    canary_secret = "CANARY-BINANCE-SECRET-999"
    canary_bearer = "Bearer CANARY-JWT-TOKEN-888"

    with correlation_scope(
        correlation_id="corr-cry264-1",
        workspace_id="ws-1",
        bot_id="bot-1",
        decision_id="dec-1",
    ):
        with correlation_scope(candidate_id="cand-1", plan_id="plan-1"):
            with correlation_scope(intent_id="intent-1", order_id="ord-1"):
                with correlation_scope(fill_id="fill-1", trade_id="trade-1"):
                    ctx = current_correlation_context()
                    assert ctx is not None
                    assert ctx.correlation_id == "corr-cry264-1"
                    assert ctx.decision_id == "dec-1"
                    assert ctx.plan_id == "plan-1"
                    assert ctx.trade_id == "trade-1"

                    rec = emit_structured_event(
                        logger,
                        logging.INFO,
                        "paper.trade.closed",
                        message_vi="Đã đóng giao dịch PAPER theo đúng tín hiệu.",
                        fields={
                            "api_secret": canary_secret,
                            "authorization": canary_bearer,
                            "symbol": "BTCUSDT",
                        },
                    )
                    assert rec["event"] == "paper.trade.closed"
                    assert rec["correlation_id"] == "corr-cry264-1"
                    assert not contains_secret_canary(rec, (canary_secret, "CANARY-JWT-TOKEN-888"))

                    alerts = evaluate_alert_thresholds(
                        OperationalMetricsSnapshot(
                            evaluated_at=datetime(2026, 12, 11, 12, 0, tzinfo=UTC),
                            unprotected_exposure_count=1,
                            unknown_orders_count=2,
                            outbox_pending_lag_seconds=120,
                        )
                    )
                    assert len(alerts) == 3
                    assert alerts[0].severity is AlertSeverity.CRITICAL
                    assert alerts[0].correlation_id == "corr-cry264-1"
                    assert alerts[0].entity_refs["trade_id"] == "trade-1"
                    assert alerts[0].entity_refs["order_id"] == "ord-1"

    assert current_correlation_context() is None


def test_metric_labels_prevent_cardinality_explosion_and_retention_protects_ledgers() -> None:
    """Nhãn metric loại bỏ ID/symbol thô; retention không bao giờ xóa ledger audit/trade."""
    labels = sanitize_metric_labels(
        {
            "service": "admin-web",
            "environment": "paper",
            "order_id": "raw-order-uuid-should-drop",
            "symbol": "BTCUSDT",
            "status": "OK",
        }
    )
    assert labels == (("environment", "paper"), ("service", "admin-web"), ("status", "OK"))

    reg = OperationalMetricsRegistry()
    reg.inc_counter(
        "api_requests_total",
        labels={"service": "admin-web", "order_id": "ord-1"},
    )
    reg.inc_counter(
        "api_requests_total",
        labels={"service": "admin-web", "order_id": "ord-2"},
    )
    assert reg.get_counter("api_requests_total", labels={"service": "admin-web"}) == 2
    reg.set_gauge("outbox_lag_seconds", 12.5, labels={"service": "worker"})
    assert reg.get_gauge("outbox_lag_seconds", labels={"service": "worker"}) == 12.5

    assert DATA_CLASS_RETENTION_DAYS[DataRetentionClass.SECURITY_AUDIT_LEDGER] is None
    assert DATA_CLASS_RETENTION_DAYS[DataRetentionClass.TRADE_EXECUTION_LEDGER] is None
    assert DATA_CLASS_RETENTION_DAYS[DataRetentionClass.OUTBOX_DELIVERED] == 30
