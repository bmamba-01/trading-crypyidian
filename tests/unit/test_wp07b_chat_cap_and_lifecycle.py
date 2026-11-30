"""TDD unit tests cho WP-07B: rate-cap liên-bot theo chat và thông báo INVALIDATION/EXPIRY."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4, uuid5

import pytest

from trading_bot.adapters.database.repositories.telegram_signals import (
    DetectedSignalLifecycle,
    SignalDeliveryClaim,
    SignalLifecycleClaim,
    SignalSubscriptionTarget,
    TelegramSignalRepository,
)
from trading_bot.adapters.telegram.bot_api_sender import TelegramApiError
from trading_bot.adapters.telegram.recording_sender import RecordingTelegramSender
from trading_bot.app import create_app
from trading_bot.application.bot_dispatcher import (
    BOT_DECISION_NAMESPACE,
    BotDecisionStatus,
    _decision_payload,
    _hash,
)
from trading_bot.application.telegram_signals import (
    SUPPRESSED_CHAT_HOURLY_CAP,
    ChatRateCapPolicy,
    SignalLifecycleEvent,
    TelegramDeliveryPolicy,
    TelegramSignalCandidate,
    TelegramSignalFilters,
    throttle_reason,
)
from trading_bot.config.settings import AppSettings
from trading_bot.workers.telegram_signal_worker import TelegramSignalDeliveryWorker

NOW = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
WORKSPACE = uuid4()
BOT_A = uuid4()
BOT_B = uuid4()
SUB_A = uuid4()
SUB_B = uuid4()
SHARED_CHAT_ID = 987654321


def _candidate(
    bot_decision_id: UUID | None = None, *, symbol: str = "BTCUSDT"
) -> TelegramSignalCandidate:
    return TelegramSignalCandidate(
        decision_id=bot_decision_id or uuid4(),
        symbol=symbol,
        direction="LONG",
        timeframe="15m",
        strategy_id="H01",
        strategy_release_id="h01-v1",
        reference_price=Decimal("90000"),
        signal_at=NOW - timedelta(seconds=15),
        expires_at=NOW + timedelta(minutes=30),
        reason_code="H01_TREND_LONG",
        detail_vi="Xu hướng tăng xác nhận.",
    )


class _FakeUow:
    def __init__(self, *_args: object, **_kwargs: object) -> None:
        self.session = object()

    async def __aenter__(self) -> _FakeUow:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None


class _MultiBotChatCapRepository:
    """Fake repository hỗ trợ nhiều bot dùng chung chat_id + phát hiện lifecycle."""

    def __init__(
        self,
        *,
        targets: tuple[SignalSubscriptionTarget, ...],
        candidates_by_bot: dict[UUID, list[TelegramSignalCandidate]],
        detected_by_bot: dict[UUID, list[DetectedSignalLifecycle]] | None = None,
        lifecycle_claims_by_bot: dict[UUID, list[SignalLifecycleClaim]] | None = None,
    ) -> None:
        self.targets = targets
        self.candidates_by_bot = candidates_by_bot
        self.detected_by_bot = detected_by_bot or {}
        self.lifecycle_claims_by_bot = lifecycle_claims_by_bot or {}
        self.enqueued: list[tuple[UUID, UUID, UUID]] = []
        self.claimed_deliveries: set[UUID] = set()
        self.sent_deliveries: list[UUID] = []
        self.suppressed_deliveries: list[tuple[UUID, str]] = []
        self.sent_timestamps_by_bot: dict[UUID, list[tuple[int, datetime]]] = {
            t.bot_id: [] for t in targets
        }
        self.enqueued_lifecycle: list[tuple[UUID, UUID, str, str]] = []
        self.sent_lifecycle: list[UUID] = []
        self.failed_lifecycle: list[tuple[UUID, str, datetime, int, int]] = []
        self.claim_args: list[dict[str, object]] = []

    async def list_enabled_subscriptions(
        self, *, workspace_id: UUID
    ) -> tuple[SignalSubscriptionTarget, ...]:
        assert workspace_id == WORKSPACE
        return self.targets

    async def recent_candidates(
        self, *, workspace_id: UUID, bot_id: UUID, **_kwargs: object
    ) -> tuple[TelegramSignalCandidate, ...]:
        assert workspace_id == WORKSPACE
        return tuple(self.candidates_by_bot.get(bot_id, ()))

    async def enqueue_delivery(
        self, *, bot_id: UUID, subscription_id: UUID, decision_id: UUID, **_kwargs: object
    ) -> bool:
        item = (bot_id, subscription_id, decision_id)
        if item not in self.enqueued:
            self.enqueued.append(item)
        return True

    async def recent_chat_delivery_timestamps(
        self, *, workspace_id: UUID, bot_id: UUID, since: datetime, now: datetime
    ) -> list[tuple[int, datetime]]:
        assert workspace_id == WORKSPACE
        return [
            (chat_id, at)
            for chat_id, at in self.sent_timestamps_by_bot.get(bot_id, ())
            if at >= since and at <= now + timedelta(minutes=1)
        ]

    async def claim_one(
        self,
        *,
        bot_id: UUID,
        now: datetime,
        throttle: object = None,
        chat_rate_cap: ChatRateCapPolicy | None = None,
        chat_recent_by_chat: Mapping[int, Sequence[datetime]] | None = None,
        **_kwargs: object,
    ) -> SignalDeliveryClaim | None:
        self.claim_args.append(
            {
                "bot_id": bot_id,
                "chat_rate_cap": chat_rate_cap,
                "chat_recent_by_chat": dict(chat_recent_by_chat or {}),
            }
        )
        for enq_bot_id, sub_id, dec_id in self.enqueued:
            if enq_bot_id != bot_id or dec_id in self.claimed_deliveries:
                continue
            self.claimed_deliveries.add(dec_id)
            target = next(t for t in self.targets if t.subscription_id == sub_id)
            candidate = next(c for c in self.candidates_by_bot[bot_id] if c.decision_id == dec_id)
            chat_recent = (chat_recent_by_chat or {}).get(target.chat_id, ())
            reason = throttle_reason(
                candidate,
                [],
                now=now,
                policy=target.delivery_policy,
                chat_recent=chat_recent,
                chat_policy=chat_rate_cap,
            )
            if reason is not None:
                self.suppressed_deliveries.append((dec_id, reason))
                return SignalDeliveryClaim(
                    delivery_id=dec_id,
                    subscription_id=sub_id,
                    bot_id=bot_id,
                    decision_id=dec_id,
                    attempts=0,
                    chat_id=target.chat_id,
                    candidate=candidate,
                    filtered=True,
                    suppressed_reason=reason,
                    thread_id=target.report_thread_id,
                )
            return SignalDeliveryClaim(
                delivery_id=dec_id,
                subscription_id=sub_id,
                bot_id=bot_id,
                decision_id=dec_id,
                attempts=1,
                chat_id=target.chat_id,
                candidate=candidate,
            )
        return None

    async def renew_claim(self, **_kwargs: object) -> bool:
        return True

    async def mark_sent(
        self, *, bot_id: UUID, delivery_id: UUID, sent_at: datetime, **_kw: object
    ) -> bool:
        self.sent_deliveries.append(delivery_id)
        target = next(t for t in self.targets if t.bot_id == bot_id)
        self.sent_timestamps_by_bot[bot_id].append((target.chat_id, sent_at))
        return True

    async def detect_lifecycle_events(
        self, *, workspace_id: UUID, bot_id: UUID, **_kwargs: object
    ) -> list[DetectedSignalLifecycle]:
        assert workspace_id == WORKSPACE
        return list(self.detected_by_bot.get(bot_id, ()))

    async def enqueue_lifecycle_notification(
        self,
        *,
        subscription_id: UUID,
        decision_id: UUID,
        event_kind: str,
        reason_code: str,
        **_kwargs: object,
    ) -> UUID | None:
        item = (subscription_id, decision_id, event_kind, reason_code)
        if item not in self.enqueued_lifecycle:
            self.enqueued_lifecycle.append(item)
            return uuid4()
        return None

    async def claim_one_lifecycle(
        self, *, bot_id: UUID, **_kwargs: object
    ) -> SignalLifecycleClaim | None:
        queue = self.lifecycle_claims_by_bot.get(bot_id, [])
        if queue:
            return queue.pop(0)
        return None

    async def renew_lifecycle_claim(self, **_kwargs: object) -> bool:
        return True

    async def mark_lifecycle_sent(self, *, notification_id: UUID, **_kwargs: object) -> bool:
        self.sent_lifecycle.append(notification_id)
        return True

    async def mark_lifecycle_failed(
        self,
        *,
        notification_id: UUID,
        available_at: datetime,
        error_code: str,
        max_attempts: int,
        attempts: int,
        **_kwargs: object,
    ) -> bool:
        self.failed_lifecycle.append(
            (notification_id, error_code, available_at, max_attempts, attempts)
        )
        return True


async def _no_sleep() -> None:
    return None


@pytest.mark.asyncio
async def test_worker_enforces_cross_bot_chat_hourly_cap_across_two_bots() -> None:
    cand_a = _candidate(symbol="BTCUSDT")
    cand_b = _candidate(symbol="ETHUSDT")
    target_a = SignalSubscriptionTarget(
        SUB_A,
        BOT_A,
        SHARED_CHAT_ID,
        TelegramSignalFilters(),
        delivery_policy=TelegramDeliveryPolicy(max_per_hour=6, max_per_day=24),
    )
    target_b = SignalSubscriptionTarget(
        SUB_B,
        BOT_B,
        SHARED_CHAT_ID,
        TelegramSignalFilters(),
        delivery_policy=TelegramDeliveryPolicy(max_per_hour=6, max_per_day=24),
    )
    repo = _MultiBotChatCapRepository(
        targets=(target_a, target_b),
        candidates_by_bot={BOT_A: [cand_a], BOT_B: [cand_b]},
    )
    sender = RecordingTelegramSender()
    worker = TelegramSignalDeliveryWorker(
        session_factory=object(),  # type: ignore[arg-type]
        workspace_id=WORKSPACE,
        sender=sender,
        worker_id="chat-cap-worker",
        now=lambda: NOW,
        sleep=lambda _s: _no_sleep(),
        unit_of_work=_FakeUow,  # type: ignore[arg-type]
        repository=lambda _s: repo,  # type: ignore[arg-type]
        chat_rate_cap=ChatRateCapPolicy(max_per_hour=1, max_per_day=10),
    )

    sent = await worker.tick()
    assert sent == 1
    assert repo.sent_deliveries == [cand_a.decision_id]
    assert repo.suppressed_deliveries == [(cand_b.decision_id, SUPPRESSED_CHAT_HOURLY_CAP)]
    assert len(sender.messages) == 1


@pytest.mark.asyncio
async def test_worker_proactive_lifecycle_enqueue_deliver_filter_and_retry_matrix() -> None:
    dec_exp = uuid4()
    dec_inv = uuid4()
    notif_exp_id = uuid4()
    notif_filtered_id = uuid4()
    notif_dead_id = uuid4()
    event_exp = SignalLifecycleEvent(
        decision_id=dec_exp,
        symbol="BTCUSDT",
        direction="LONG",
        timeframe="15m",
        strategy_id="H01",
        strategy_release_id="h01-v1",
        reference_price=Decimal("90000"),
        signal_at=NOW - timedelta(hours=2),
        expires_at=NOW - timedelta(minutes=10),
        event_kind="EXPIRY",
        reason_code="SIGNAL_EXPIRED_AFTER_SENT",
        detail_vi="Tín hiệu đã quá thời điểm hết hiệu lực.",
        occurred_at=NOW,
    )
    event_inv = SignalLifecycleEvent(
        decision_id=dec_inv,
        symbol="ETHUSDT",
        direction="SHORT",
        timeframe="15m",
        strategy_id="H01",
        strategy_release_id="h01-v1",
        reference_price=Decimal("3200"),
        signal_at=NOW - timedelta(hours=1),
        expires_at=NOW + timedelta(hours=1),
        event_kind="INVALIDATION",
        reason_code="STOP_LEVEL_BREACHED",
        detail_vi="Giá đã chạm mức dừng lỗ/vô hiệu hóa (SL).",
        occurred_at=NOW,
    )
    target_a = SignalSubscriptionTarget(
        SUB_A,
        BOT_A,
        SHARED_CHAT_ID,
        delivery_policy=TelegramDeliveryPolicy(
            notification_types=("CANDIDATE", "INVALIDATION", "EXPIRY")
        ),
    )
    # Bot B tắt EXPIRY nên không được enqueue EXPIRY
    target_b = SignalSubscriptionTarget(
        SUB_B,
        BOT_B,
        SHARED_CHAT_ID,
        delivery_policy=TelegramDeliveryPolicy(notification_types=("CANDIDATE",)),
    )
    repo = _MultiBotChatCapRepository(
        targets=(target_a, target_b),
        candidates_by_bot={},
        detected_by_bot={
            BOT_A: [
                DetectedSignalLifecycle(
                    SUB_A,
                    dec_exp,
                    "EXPIRY",
                    "SIGNAL_EXPIRED_AFTER_SENT",
                    "Tín hiệu đã hết hiệu lực.",
                )
            ],
            BOT_B: [
                DetectedSignalLifecycle(
                    SUB_B,
                    dec_inv,
                    "EXPIRY",
                    "SIGNAL_EXPIRED_AFTER_SENT",
                    "Sẽ không được enqueue vì target_b tắt EXPIRY.",
                )
            ],
        },
        lifecycle_claims_by_bot={
            BOT_A: [
                SignalLifecycleClaim(
                    notification_id=notif_filtered_id,
                    subscription_id=SUB_A,
                    bot_id=BOT_A,
                    decision_id=dec_exp,
                    attempts=0,
                    chat_id=SHARED_CHAT_ID,
                    event=event_exp,
                    filtered=True,
                    suppressed_reason="SIGNAL_QUIET_HOURS",
                ),
                SignalLifecycleClaim(
                    notification_id=notif_exp_id,
                    subscription_id=SUB_A,
                    bot_id=BOT_A,
                    decision_id=dec_exp,
                    attempts=1,
                    chat_id=SHARED_CHAT_ID,
                    event=event_exp,
                    thread_id=88,
                ),
                SignalLifecycleClaim(
                    notification_id=notif_dead_id,
                    subscription_id=SUB_A,
                    bot_id=BOT_A,
                    decision_id=dec_inv,
                    attempts=1,
                    chat_id=SHARED_CHAT_ID,
                    event=event_inv,
                ),
            ]
        },
    )

    class _MixedSender:
        def __init__(self) -> None:
            self.sent: list[tuple[int, str, int | None]] = []

        async def send_message(
            self,
            chat_id: int,
            text: str,
            *,
            message_thread_id: int | None = None,
            reply_to_message_id: int | None = None,
        ) -> None:
            del reply_to_message_id
            if "MẤT HIỆU LỰC" in text:
                raise TelegramApiError(code="TELEGRAM_HTTP_403", status_code=403)
            self.sent.append((chat_id, text, message_thread_id))

        async def send_link_confirmation(self, chat_id: int, text: str, callback_data: str) -> None:
            del chat_id, text, callback_data

        async def answer_callback(self, callback_id: str, text: str) -> None:
            del callback_id, text

    sender = _MixedSender()
    worker = TelegramSignalDeliveryWorker(
        session_factory=object(),  # type: ignore[arg-type]
        workspace_id=WORKSPACE,
        sender=sender,  # type: ignore[arg-type]
        worker_id="lifecycle-worker",
        now=lambda: NOW,
        sleep=lambda _s: _no_sleep(),
        unit_of_work=_FakeUow,  # type: ignore[arg-type]
        repository=lambda _s: repo,  # type: ignore[arg-type]
    )

    sent = await worker.tick()
    assert sent == 1
    assert repo.enqueued_lifecycle == [(SUB_A, dec_exp, "EXPIRY", "SIGNAL_EXPIRED_AFTER_SENT")]
    assert repo.sent_lifecycle == [notif_exp_id]
    assert len(sender.sent) == 1
    assert sender.sent[0][0] == SHARED_CHAT_ID
    assert "TÍN HIỆU HẾT HIỆU LỰC" in sender.sent[0][1]
    assert sender.sent[0][2] == 88
    # Lỗi 403 vĩnh viễn → max_attempts=1 để chuyển thẳng DEAD ở attempt 1
    assert repo.failed_lifecycle == [(notif_dead_id, "TELEGRAM_HTTP_403", NOW, 1, 1)]


@pytest.mark.asyncio
async def test_repository_detect_lifecycle_events_prioritizes_invalidation() -> None:
    def _decision_row(
        *,
        key: str,
        symbol: str,
        direction: str,
        sig_at: datetime,
        exp_at: datetime,
    ) -> tuple[UUID, dict[str, object], str]:
        idem = f"wp07b-test:{key}"
        dec_id = uuid5(BOT_DECISION_NAMESPACE, f"decision:{idem}")
        candidate_dict = {
            "symbol": symbol,
            "direction": direction,
            "strategy_id": "H01",
            "strategy_release_id": "h01-v1",
            "reference_price": "90000",
            "signal_at": sig_at.isoformat(),
            "expires_at": exp_at.isoformat(),
            "reason_code": "H01_TREND",
            "detail_vi": "Tín hiệu thử nghiệm.",
        }
        values: dict[str, object] = {
            "decision_id": dec_id,
            "job_id": uuid4(),
            "workspace_id": WORKSPACE,
            "bot_id": BOT_A,
            "account_id": uuid4(),
            "evidence_id": uuid4(),
            "evidence_hash": "0" * 64,
            "feature_snapshot_id": "snap-1",
            "bot_config_version_id": uuid4(),
            "bot_config_hash": "1" * 64,
            "root_settings_version_id": uuid4(),
            "root_settings_hash": "2" * 64,
            "strategy_release_id": "h01-v1",
            "strategy_release_hash": "3" * 64,
            "strategy_parameters": (),
            "model_release_id": None,
            "evaluated_at": sig_at,
            "status": BotDecisionStatus.CANDIDATE,
            "reason_code": "H01_TREND",
            "detail_vi": "Tín hiệu thử nghiệm.",
            "decision_snapshot_id": "ds-1",
            "candidate_json": (
                f'{{"symbol":"{symbol}","direction":"{direction}","strategy_id":"H01",'
                f'"strategy_release_id":"h01-v1","reference_price":"90000",'
                f'"signal_at":"{sig_at.isoformat()}","expires_at":"{exp_at.isoformat()}",'
                f'"reason_code":"H01_TREND","detail_vi":"Tín hiệu thử nghiệm."}}'
            ),
            "gate_details": (),
            "idempotency_key": idem,
        }
        del candidate_dict
        payload = _decision_payload(values)
        return dec_id, payload, _hash(payload)

    dec_sl, pl_sl, h_sl = _decision_row(
        key="sl",
        symbol="BTCUSDT",
        direction="LONG",
        sig_at=NOW - timedelta(hours=3),
        exp_at=NOW - timedelta(minutes=30),
    )
    dec_opposing_old, pl_opp_old, h_opp_old = _decision_row(
        key="opp-old",
        symbol="ETHUSDT",
        direction="LONG",
        sig_at=NOW - timedelta(hours=2),
        exp_at=NOW + timedelta(minutes=30),
    )
    dec_expired, pl_exp, h_exp = _decision_row(
        key="exp",
        symbol="SOLUSDT",
        direction="SHORT",
        sig_at=NOW - timedelta(hours=2),
        exp_at=NOW - timedelta(minutes=15),
    )
    dec_opposing_new, opposing_payload, opposing_hash = _decision_row(
        key="opp-new",
        symbol="ETHUSDT",
        direction="SHORT",
        sig_at=NOW - timedelta(minutes=20),
        exp_at=NOW + timedelta(hours=1),
    )

    rows_sent = [
        SimpleNamespace(
            subscription_id=SUB_A,
            timeframe="15m",
            decision_record_id=dec_id,
            decision_workspace_id=WORKSPACE,
            decision_bot_id=BOT_A,
            decision_status="CANDIDATE",
            decision_reason_code="H01_TREND",
            decision_hash=d_hash,
            decision_payload=payload,
        )
        for dec_id, payload, d_hash in (
            (dec_sl, pl_sl, h_sl),
            (dec_opposing_old, pl_opp_old, h_opp_old),
            (dec_expired, pl_exp, h_exp),
        )
    ]

    recent_candidate_rows = [
        SimpleNamespace(
            id=dec_opposing_new,
            workspace_id=WORKSPACE,
            bot_id=BOT_A,
            status="CANDIDATE",
            reason_code="H01_TREND",
            decision_hash=opposing_hash,
            payload=opposing_payload,
            timeframe="15m",
        )
    ]

    class _SeqSession:
        def __init__(self) -> None:
            self.step = 0

        async def execute(self, _stmt: object) -> object:
            self.step += 1
            if self.step == 1:
                return rows_sent
            if self.step == 2:
                # SignalOutcomeRecord invalidated for dec_sl
                return [SimpleNamespace(decision_id=dec_sl, scored_at=NOW - timedelta(minutes=10))]
            if self.step == 3:
                return recent_candidate_rows
            if self.step == 4:
                return []  # existing lifecycle notifications
            raise AssertionError(f"Unexpected execute call {self.step}")

    repo = TelegramSignalRepository(_SeqSession())  # type: ignore[arg-type]
    detected = await repo.detect_lifecycle_events(
        workspace_id=WORKSPACE,
        bot_id=BOT_A,
        now=NOW,
        lookback=timedelta(hours=24),
        max_expiry_lag=timedelta(hours=2),
    )
    by_dec = {item.decision_id: item for item in detected}
    assert by_dec[dec_sl].event_kind == "INVALIDATION"
    assert by_dec[dec_sl].reason_code == "STOP_LEVEL_BREACHED"
    assert by_dec[dec_opposing_old].event_kind == "INVALIDATION"
    assert by_dec[dec_opposing_old].reason_code == "OPPOSING_CANDIDATE"
    assert by_dec[dec_expired].event_kind == "EXPIRY"
    assert by_dec[dec_expired].reason_code == "SIGNAL_EXPIRED_AFTER_SENT"


@pytest.mark.asyncio
async def test_signal_worker_app_wires_chat_rate_cap_from_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(
        AppSettings(
            app_env="test",
            process_role="signal-worker",
            signal_workspace_id=WORKSPACE,
            telegram_bot_token_file=Path("/run/secrets/telegram_bot_token"),
            signal_worker_chat_max_messages_per_hour=15,
            signal_worker_chat_max_messages_per_day=60,
            telegram_trade_results_enabled=False,
            telegram_report_interval_minutes=0,
            operational_alerts_enabled=False,
        ),
        session_factory=MagicMock(),
    )
    # Trigger lifespan quickly with mocked telegram sender & noop run loops
    fake_sender = MagicMock()
    fake_sender.aclose = AsyncMock(return_value=None)
    monkeypatch.setattr(
        "trading_bot.app._build_telegram_sender",
        lambda _s, **_kw: fake_sender,
    )
    monkeypatch.setattr(
        TelegramSignalDeliveryWorker,
        "run",
        AsyncMock(return_value=None),
    )
    async with app.router.lifespan_context(app):
        worker = app.state.telegram_signal_worker
        assert worker._chat_rate_cap == ChatRateCapPolicy(max_per_hour=15, max_per_day=60)
