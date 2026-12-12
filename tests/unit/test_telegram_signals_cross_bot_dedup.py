"""Unit test chống gửi trùng tín hiệu Telegram giữa nhiều bot cùng chat_id."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from tests.unit.test_telegram_signal_delivery import _candidate

from trading_bot.application.telegram_signals import (
    SUPPRESSED_COOLDOWN,
    RecentSignalDelivery,
    SignalThrottlePolicy,
    throttle_reason,
)

NOW = datetime(2026, 12, 12, 6, 0, tzinfo=UTC)
POLICY = SignalThrottlePolicy(cooldown=timedelta(minutes=90), max_per_hour=6)
KEY = "BTCUSDT|LONG|H03|h03-donchian-v1"


def test_cross_bot_same_chat_dedup_suppresses_duplicate_within_cooldown() -> None:
    """Bot B không được gửi lại cùng kèo nếu Bot A đã gửi tới cùng chat_id trong cooldown."""
    other_bot_recent = [RecentSignalDelivery(KEY, NOW - timedelta(seconds=15))]

    reason = throttle_reason(
        _candidate(),
        [],
        now=NOW,
        policy=POLICY,
        chat_recent_deliveries=other_bot_recent,
    )
    assert reason == SUPPRESSED_COOLDOWN


def test_cross_bot_same_chat_dedup_allows_after_cooldown_or_different_signal() -> None:
    """Sau hết cooldown hoặc khác cặp/chiều/release thì vẫn được phép gửi."""
    expired = [RecentSignalDelivery(KEY, NOW - timedelta(minutes=91))]
    assert (
        throttle_reason(
            _candidate(),
            [],
            now=NOW,
            policy=POLICY,
            chat_recent_deliveries=expired,
        )
        is None
    )

    different_direction = [RecentSignalDelivery("BTCUSDT|SHORT|H03|h03-donchian-v1", NOW)]
    assert (
        throttle_reason(
            _candidate(),
            [],
            now=NOW,
            policy=POLICY,
            chat_recent_deliveries=different_direction,
        )
        is None
    )
