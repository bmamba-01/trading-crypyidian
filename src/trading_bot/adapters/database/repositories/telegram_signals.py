"""Repository opt-in và delivery ledger cho process Telegram signal-worker."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from trading_bot.adapters.database.models import (
    BotDecisionRecord,
    FeatureSnapshotRecord,
    SignalOutcomeRecord,
    TelegramBinding,
    TelegramSignalDelivery,
    TelegramSignalLifecycleNotification,
    TelegramSignalSubscription,
    UserMembership,
)
from trading_bot.application.bot_dispatcher import BotDecision
from trading_bot.application.telegram_signals import (
    SUPPRESSED_NOTIFICATION_TYPE,
    SUPPRESSED_QUIET_HOURS,
    ChatRateCapPolicy,
    RecentSignalDelivery,
    SignalLifecycleEvent,
    SignalLifecycleKind,
    SignalThrottlePolicy,
    TelegramDeliveryPolicy,
    TelegramSignalCandidate,
    TelegramSignalFilters,
    signal_dedup_key,
    throttle_reason,
)


@dataclass(frozen=True, slots=True)
class SignalSubscriptionTarget:
    subscription_id: UUID
    bot_id: UUID
    chat_id: int
    filters: TelegramSignalFilters = field(default_factory=TelegramSignalFilters)
    # TG-4: topic PAPER report của binding (kết quả trade + tổng hợp); None = chat chính.
    report_thread_id: int | None = None
    delivery_policy: TelegramDeliveryPolicy = field(default_factory=TelegramDeliveryPolicy)


@dataclass(frozen=True, slots=True)
class SignalDeliveryClaim:
    delivery_id: UUID
    subscription_id: UUID
    bot_id: UUID
    decision_id: UUID
    attempts: int
    chat_id: int
    candidate: TelegramSignalCandidate
    filtered: bool = False
    # TG-2: mã lý do khi delivery bị chặn chống spam (SUPPRESSED); None nếu không bị chặn.
    suppressed_reason: str | None = None
    # TG-4: topic tín hiệu của binding, đọc lúc claim (cấu hình hiện hành); None = chat chính.
    thread_id: int | None = None


@dataclass(frozen=True, slots=True)
class DetectedSignalLifecycle:
    """Sự kiện INVALIDATION/EXPIRY phát hiện từ dữ liệu tín hiệu đã gửi."""

    subscription_id: UUID
    decision_id: UUID
    event_kind: SignalLifecycleKind
    reason_code: str
    detail_vi: str


@dataclass(frozen=True, slots=True)
class SignalLifecycleClaim:
    """Delivery vòng đời tín hiệu đã nhận lease để gửi hoặc đã bị chặn theo policy."""

    notification_id: UUID
    subscription_id: UUID
    bot_id: UUID
    decision_id: UUID
    attempts: int
    chat_id: int
    event: SignalLifecycleEvent
    filtered: bool = False
    suppressed_reason: str | None = None
    thread_id: int | None = None


class TelegramSignalRepository:
    """Truy vấn/ghi chỉ trong UoW có workspace và bot scope."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def active_binding(
        self, *, workspace_id: UUID, membership_id: UUID
    ) -> TelegramBinding | None:
        return await self._session.scalar(
            select(TelegramBinding)
            .where(
                TelegramBinding.workspace_id == workspace_id,
                TelegramBinding.membership_id == membership_id,
                TelegramBinding.verified_at.is_not(None),
                TelegramBinding.revoked_at.is_(None),
            )
            .with_for_update(read=True)
        )

    async def get_subscription(
        self, *, workspace_id: UUID, membership_id: UUID, bot_id: UUID
    ) -> TelegramSignalSubscription | None:
        return await self._session.scalar(
            select(TelegramSignalSubscription).where(
                TelegramSignalSubscription.workspace_id == workspace_id,
                TelegramSignalSubscription.membership_id == membership_id,
                TelegramSignalSubscription.bot_id == bot_id,
            )
        )

    async def put_subscription(
        self,
        *,
        workspace_id: UUID,
        membership_id: UUID,
        bot_id: UUID,
        binding: TelegramBinding,
        enabled: bool,
        filters: TelegramSignalFilters | None = None,
        delivery_policy: TelegramDeliveryPolicy | None = None,
    ) -> TelegramSignalSubscription:
        try:
            chat_id = int(binding.telegram_user_id)
        except (TypeError, ValueError) as error:
            raise ValueError("Telegram binding không có private chat ID hợp lệ.") from error
        if chat_id <= 0:
            raise ValueError("Telegram binding không có private chat ID hợp lệ.")
        row = await self.get_subscription(
            workspace_id=workspace_id, membership_id=membership_id, bot_id=bot_id
        )
        if row is None:
            row = TelegramSignalSubscription(
                id=uuid4(),
                workspace_id=workspace_id,
                membership_id=membership_id,
                bot_id=bot_id,
                telegram_binding_id=binding.id,
                telegram_chat_id=chat_id,
                enabled=enabled,
                **(filters.as_dict() if filters is not None else TelegramSignalFilters().as_dict()),
                delivery_policy=(
                    delivery_policy.as_dict()
                    if delivery_policy is not None
                    else TelegramDeliveryPolicy().as_dict()
                ),
            )
            self._session.add(row)
        else:
            row.telegram_binding_id = binding.id
            row.telegram_chat_id = chat_id
            row.enabled = enabled
            if filters is not None:
                for name, values in filters.as_dict().items():
                    setattr(row, name, values)
            if delivery_policy is not None:
                row.delivery_policy = delivery_policy.as_dict()
        await self._session.flush()
        return row

    async def set_bot_subscription_enabled(
        self,
        *,
        workspace_id: UUID,
        membership_id: UUID,
        bot_id: UUID,
        enabled: bool,
    ) -> bool:
        result = await self._session.execute(
            update(TelegramSignalSubscription)
            .where(
                TelegramSignalSubscription.workspace_id == workspace_id,
                TelegramSignalSubscription.membership_id == membership_id,
                TelegramSignalSubscription.bot_id == bot_id,
            )
            .values(enabled=enabled)
        )
        return bool(getattr(result, "rowcount", 0))

    async def set_membership_enabled(
        self, *, workspace_id: UUID, membership_id: UUID, enabled: bool
    ) -> int:
        result = await self._session.execute(
            update(TelegramSignalSubscription)
            .where(
                TelegramSignalSubscription.workspace_id == workspace_id,
                TelegramSignalSubscription.membership_id == membership_id,
            )
            .values(enabled=enabled)
        )
        return int(getattr(result, "rowcount", 0) or 0)

    async def disable_membership(self, *, workspace_id: UUID, membership_id: UUID) -> int:
        return await self.set_membership_enabled(
            workspace_id=workspace_id, membership_id=membership_id, enabled=False
        )

    async def list_enabled_subscriptions(
        self, *, workspace_id: UUID
    ) -> tuple[SignalSubscriptionTarget, ...]:
        rows = await self._session.execute(
            select(
                TelegramSignalSubscription.id,
                TelegramSignalSubscription.bot_id,
                TelegramSignalSubscription.telegram_chat_id,
                TelegramSignalSubscription.symbols,
                TelegramSignalSubscription.timeframes,
                TelegramSignalSubscription.directions,
                TelegramSignalSubscription.strategy_ids,
                TelegramSignalSubscription.setup_codes,
                TelegramBinding.report_thread_id,
                TelegramSignalSubscription.delivery_policy,
            )
            .join(
                TelegramBinding,
                and_(
                    TelegramBinding.workspace_id == TelegramSignalSubscription.workspace_id,
                    TelegramBinding.id == TelegramSignalSubscription.telegram_binding_id,
                    TelegramBinding.membership_id == TelegramSignalSubscription.membership_id,
                ),
            )
            .join(
                UserMembership,
                and_(
                    UserMembership.workspace_id == TelegramSignalSubscription.workspace_id,
                    UserMembership.id == TelegramSignalSubscription.membership_id,
                ),
            )
            .where(
                TelegramSignalSubscription.workspace_id == workspace_id,
                TelegramSignalSubscription.enabled.is_(True),
                TelegramBinding.verified_at.is_not(None),
                TelegramBinding.revoked_at.is_(None),
                UserMembership.status == "ACTIVE",
            )
        )
        return tuple(
            SignalSubscriptionTarget(
                row.id,
                row.bot_id,
                int(row.telegram_chat_id),
                TelegramSignalFilters(
                    symbols=tuple(row.symbols),
                    timeframes=tuple(row.timeframes),
                    directions=tuple(row.directions),
                    strategy_ids=tuple(row.strategy_ids),
                    setup_codes=tuple(row.setup_codes),
                ),
                int(row.report_thread_id) if row.report_thread_id is not None else None,
                TelegramDeliveryPolicy.from_dict(row.delivery_policy),
            )
            for row in rows
        )

    async def recent_candidates(
        self,
        *,
        workspace_id: UUID,
        bot_id: UUID,
        created_after: datetime,
        limit: int = 100,
    ) -> tuple[TelegramSignalCandidate, ...]:
        rows = await self._session.execute(
            select(
                BotDecisionRecord.id,
                BotDecisionRecord.workspace_id,
                BotDecisionRecord.bot_id,
                BotDecisionRecord.status,
                BotDecisionRecord.reason_code,
                BotDecisionRecord.decision_hash,
                BotDecisionRecord.payload,
                BotDecisionRecord.created_at,
            )
            .where(
                BotDecisionRecord.workspace_id == workspace_id,
                BotDecisionRecord.bot_id == bot_id,
                BotDecisionRecord.status == "CANDIDATE",
                BotDecisionRecord.created_at >= created_after,
            )
            .order_by(BotDecisionRecord.created_at, BotDecisionRecord.id)
            .limit(limit)
        )
        candidates: list[TelegramSignalCandidate] = []
        for row in rows:
            decision = _verified_decision(row)
            feature_timeframe = await self._session.scalar(
                select(FeatureSnapshotRecord.timeframe).where(
                    FeatureSnapshotRecord.workspace_id == workspace_id,
                    FeatureSnapshotRecord.snapshot_id == decision.feature_snapshot_id,
                )
            )
            if feature_timeframe is None:
                continue
            candidates.append(
                _candidate_from_decision(row, str(feature_timeframe), decision=decision)
            )
        return tuple(candidates)

    async def enqueue_delivery(
        self,
        *,
        workspace_id: UUID,
        bot_id: UUID,
        subscription_id: UUID,
        decision_id: UUID,
        available_at: datetime,
    ) -> bool:
        inserted = await self._session.scalar(
            insert(TelegramSignalDelivery)
            .values(
                id=uuid4(),
                workspace_id=workspace_id,
                bot_id=bot_id,
                subscription_id=subscription_id,
                decision_id=decision_id,
                status="PENDING",
                attempts=0,
                available_at=available_at,
            )
            .on_conflict_do_nothing(
                index_elements=["workspace_id", "subscription_id", "decision_id"]
            )
            .returning(TelegramSignalDelivery.id)
        )
        return inserted is not None

    async def recent_chat_delivery_timestamps(
        self,
        *,
        workspace_id: UUID,
        bot_id: UUID,
        since: datetime,
        now: datetime,
    ) -> list[tuple[int, datetime]]:
        """Thời điểm các tin tín hiệu đã/đang gửi của bot này để cộng dồn trần theo chat."""
        rows = await self._session.execute(
            select(
                TelegramSignalSubscription.telegram_chat_id,
                TelegramSignalDelivery.status,
                TelegramSignalDelivery.sent_at,
            )
            .join(
                TelegramSignalSubscription,
                and_(
                    TelegramSignalSubscription.workspace_id == TelegramSignalDelivery.workspace_id,
                    TelegramSignalSubscription.bot_id == TelegramSignalDelivery.bot_id,
                    TelegramSignalSubscription.id == TelegramSignalDelivery.subscription_id,
                ),
            )
            .where(
                TelegramSignalDelivery.workspace_id == workspace_id,
                TelegramSignalDelivery.bot_id == bot_id,
                or_(
                    and_(
                        TelegramSignalDelivery.status == "SENT",
                        TelegramSignalDelivery.sent_at >= since,
                    ),
                    and_(
                        TelegramSignalDelivery.status == "PROCESSING",
                        TelegramSignalDelivery.lease_expires_at > now,
                    ),
                ),
            )
        )
        return [
            (int(chat_id), sent_at if status == "SENT" and isinstance(sent_at, datetime) else now)
            for chat_id, status, sent_at in rows
        ]

    async def claim_one(
        self,
        *,
        workspace_id: UUID,
        bot_id: UUID,
        worker_id: str,
        now: datetime,
        lease_duration: timedelta,
        max_attempts: int,
        throttle: SignalThrottlePolicy | None = None,
        chat_rate_cap: ChatRateCapPolicy | None = None,
        chat_recent_by_chat: Mapping[int, Sequence[datetime]] | None = None,
    ) -> SignalDeliveryClaim | None:
        query = (
            select(
                TelegramSignalDelivery,
                TelegramSignalSubscription.telegram_chat_id,
                TelegramSignalSubscription.symbols.label("filter_symbols"),
                TelegramSignalSubscription.timeframes.label("filter_timeframes"),
                TelegramSignalSubscription.directions.label("filter_directions"),
                TelegramSignalSubscription.strategy_ids.label("filter_strategy_ids"),
                TelegramSignalSubscription.setup_codes.label("filter_setup_codes"),
                TelegramSignalSubscription.delivery_policy.label("delivery_policy"),
                TelegramBinding.signal_thread_id.label("signal_thread_id"),
                BotDecisionRecord.id.label("decision_record_id"),
                BotDecisionRecord.workspace_id.label("decision_workspace_id"),
                BotDecisionRecord.bot_id.label("decision_bot_id"),
                BotDecisionRecord.status.label("decision_status"),
                BotDecisionRecord.reason_code.label("decision_reason_code"),
                BotDecisionRecord.decision_hash.label("decision_hash"),
                BotDecisionRecord.payload.label("decision_payload"),
                BotDecisionRecord.created_at.label("decision_created_at"),
            )
            .join(
                TelegramSignalSubscription,
                and_(
                    TelegramSignalSubscription.workspace_id == TelegramSignalDelivery.workspace_id,
                    TelegramSignalSubscription.bot_id == TelegramSignalDelivery.bot_id,
                    TelegramSignalSubscription.id == TelegramSignalDelivery.subscription_id,
                ),
            )
            .join(
                BotDecisionRecord,
                and_(
                    BotDecisionRecord.workspace_id == TelegramSignalDelivery.workspace_id,
                    BotDecisionRecord.id == TelegramSignalDelivery.decision_id,
                    BotDecisionRecord.bot_id == TelegramSignalDelivery.bot_id,
                ),
            )
            .join(
                TelegramBinding,
                and_(
                    TelegramBinding.workspace_id == TelegramSignalSubscription.workspace_id,
                    TelegramBinding.id == TelegramSignalSubscription.telegram_binding_id,
                    TelegramBinding.membership_id == TelegramSignalSubscription.membership_id,
                ),
            )
            .join(
                UserMembership,
                and_(
                    UserMembership.workspace_id == TelegramSignalSubscription.workspace_id,
                    UserMembership.id == TelegramSignalSubscription.membership_id,
                ),
            )
            .where(
                TelegramSignalDelivery.workspace_id == workspace_id,
                TelegramSignalDelivery.bot_id == bot_id,
                TelegramSignalSubscription.enabled.is_(True),
                TelegramSignalDelivery.attempts < max_attempts,
                TelegramSignalDelivery.available_at <= now,
                or_(
                    TelegramSignalDelivery.status == "PENDING",
                    and_(
                        TelegramSignalDelivery.status == "PROCESSING",
                        TelegramSignalDelivery.lease_expires_at <= now,
                    ),
                ),
                BotDecisionRecord.status == "CANDIDATE",
                TelegramBinding.verified_at.is_not(None),
                TelegramBinding.revoked_at.is_(None),
                UserMembership.status == "ACTIVE",
            )
            .order_by(TelegramSignalDelivery.available_at, TelegramSignalDelivery.created_at)
            .limit(1)
            .with_for_update(of=TelegramSignalDelivery, skip_locked=True)
        )
        result = (await self._session.execute(query)).first()
        if result is None:
            return None
        delivery = result[0]
        chat_id = int(result.telegram_chat_id)
        thread_id = int(result.signal_thread_id) if result.signal_thread_id is not None else None
        decision = _verified_decision(result, prefixed=True)
        timeframe = await self._session.scalar(
            select(FeatureSnapshotRecord.timeframe).where(
                FeatureSnapshotRecord.workspace_id == workspace_id,
                FeatureSnapshotRecord.snapshot_id == decision.feature_snapshot_id,
            )
        )
        if timeframe is None:
            delivery.status = "DEAD"
            delivery.last_error_code = "SIGNAL_TIMEFRAME_UNAVAILABLE"
            delivery.lease_owner = None
            delivery.lease_expires_at = None
            return None
        candidate = _candidate_from_decision(
            result, str(timeframe), prefixed=True, decision=decision
        )
        filters = TelegramSignalFilters(
            symbols=tuple(result.filter_symbols),
            timeframes=tuple(result.filter_timeframes),
            directions=tuple(result.filter_directions),
            strategy_ids=tuple(result.filter_strategy_ids),
            setup_codes=tuple(result.filter_setup_codes),
        )
        if not filters.matches(candidate):
            delivery.status = "FILTERED"
            delivery.last_error_code = "SUBSCRIPTION_FILTER_MISMATCH"
            delivery.lease_owner = None
            delivery.lease_expires_at = None
            return SignalDeliveryClaim(
                delivery_id=delivery.id,
                subscription_id=delivery.subscription_id,
                bot_id=delivery.bot_id,
                decision_id=candidate.decision_id,
                attempts=delivery.attempts,
                chat_id=chat_id,
                candidate=candidate,
                filtered=True,
            )
        raw_delivery_policy = getattr(result, "delivery_policy", None)
        if throttle is not None or raw_delivery_policy or chat_rate_cap is not None:
            effective_policy: SignalThrottlePolicy | TelegramDeliveryPolicy = (
                TelegramDeliveryPolicy.from_dict(raw_delivery_policy, fallback=throttle)
            )
            reason = await self._throttle_reason(
                workspace_id=workspace_id,
                bot_id=bot_id,
                delivery=delivery,
                candidate=candidate,
                chat_id=chat_id,
                now=now,
                policy=effective_policy,
                chat_rate_cap=chat_rate_cap,
                chat_recent_by_chat=chat_recent_by_chat,
            )
            if reason is not None:
                delivery.status = "SUPPRESSED"
                delivery.last_error_code = reason
                delivery.lease_owner = None
                delivery.lease_expires_at = None
                return SignalDeliveryClaim(
                    delivery_id=delivery.id,
                    subscription_id=delivery.subscription_id,
                    bot_id=delivery.bot_id,
                    decision_id=candidate.decision_id,
                    attempts=delivery.attempts,
                    chat_id=chat_id,
                    candidate=candidate,
                    filtered=True,
                    suppressed_reason=reason,
                )
        delivery.status = "PROCESSING"
        delivery.attempts += 1
        delivery.lease_owner = worker_id
        delivery.lease_expires_at = now + lease_duration
        return SignalDeliveryClaim(
            delivery_id=delivery.id,
            subscription_id=delivery.subscription_id,
            bot_id=delivery.bot_id,
            decision_id=candidate.decision_id,
            attempts=delivery.attempts,
            chat_id=chat_id,
            candidate=candidate,
            thread_id=thread_id,
        )

    async def _throttle_reason(
        self,
        *,
        workspace_id: UUID,
        bot_id: UUID,
        delivery: TelegramSignalDelivery,
        candidate: TelegramSignalCandidate,
        chat_id: int,
        now: datetime,
        policy: SignalThrottlePolicy | TelegramDeliveryPolicy,
        chat_rate_cap: ChatRateCapPolicy | None = None,
        chat_recent_by_chat: Mapping[int, Sequence[datetime]] | None = None,
    ) -> str | None:
        """TG-2 & WP-07B: chặn tin trùng/quá giới hạn subscription và trần chung theo chat.

        Khóa advisory theo subscription và theo chat trong transaction claim tuần tự hóa các
        replica. Lịch sử gồm tin đã SENT trong cửa sổ và tin đang PROCESSING còn lease.
        """
        await self._session.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtextextended(f"telegram-signal-throttle:{delivery.subscription_id}", 0)
                )
            )
        )
        await self._session.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtextextended(f"telegram-chat-throttle:{workspace_id}:{chat_id}", 0)
                )
            )
        )
        since = now - policy.lookback
        rows = await self._session.execute(
            select(
                TelegramSignalDelivery.status,
                TelegramSignalDelivery.sent_at,
                BotDecisionRecord.payload,
            )
            .join(
                BotDecisionRecord,
                and_(
                    BotDecisionRecord.workspace_id == TelegramSignalDelivery.workspace_id,
                    BotDecisionRecord.id == TelegramSignalDelivery.decision_id,
                    BotDecisionRecord.bot_id == TelegramSignalDelivery.bot_id,
                ),
            )
            .where(
                TelegramSignalDelivery.workspace_id == workspace_id,
                TelegramSignalDelivery.bot_id == bot_id,
                TelegramSignalDelivery.subscription_id == delivery.subscription_id,
                TelegramSignalDelivery.id != delivery.id,
                or_(
                    and_(
                        TelegramSignalDelivery.status == "SENT",
                        TelegramSignalDelivery.sent_at >= since,
                    ),
                    and_(
                        TelegramSignalDelivery.status == "PROCESSING",
                        TelegramSignalDelivery.lease_expires_at > now,
                    ),
                ),
            )
        )
        recent: list[RecentSignalDelivery] = []
        for status, sent_at, payload in rows:
            key = _payload_dedup_key(payload)
            if key is None:
                continue
            at = sent_at if status == "SENT" and isinstance(sent_at, datetime) else now
            recent.append(RecentSignalDelivery(key, at))

        cooldown_since = now - policy.cooldown_for(candidate)
        chat_rows = await self._session.execute(
            select(
                TelegramSignalDelivery.status,
                TelegramSignalDelivery.sent_at,
                BotDecisionRecord.payload,
            )
            .join(
                TelegramSignalSubscription,
                and_(
                    TelegramSignalSubscription.workspace_id == TelegramSignalDelivery.workspace_id,
                    TelegramSignalSubscription.id == TelegramSignalDelivery.subscription_id,
                ),
            )
            .join(
                BotDecisionRecord,
                and_(
                    BotDecisionRecord.workspace_id == TelegramSignalDelivery.workspace_id,
                    BotDecisionRecord.id == TelegramSignalDelivery.decision_id,
                    BotDecisionRecord.bot_id == TelegramSignalDelivery.bot_id,
                ),
            )
            .where(
                TelegramSignalDelivery.workspace_id == workspace_id,
                TelegramSignalSubscription.telegram_chat_id == chat_id,
                TelegramSignalDelivery.subscription_id != delivery.subscription_id,
                TelegramSignalDelivery.id != delivery.id,
                or_(
                    and_(
                        TelegramSignalDelivery.status == "SENT",
                        TelegramSignalDelivery.sent_at >= cooldown_since,
                    ),
                    and_(
                        TelegramSignalDelivery.status == "PROCESSING",
                        TelegramSignalDelivery.lease_expires_at > now,
                    ),
                ),
            )
        )
        chat_recent_deliveries: list[RecentSignalDelivery] = []
        for status, sent_at, payload in chat_rows:
            key = _payload_dedup_key(payload)
            if key is None:
                continue
            at = sent_at if status == "SENT" and isinstance(sent_at, datetime) else now
            chat_recent_deliveries.append(RecentSignalDelivery(key, at))

        chat_recent = (
            list(chat_recent_by_chat.get(chat_id, ()))
            if chat_rate_cap is not None and chat_recent_by_chat is not None
            else ([] if chat_rate_cap is not None else None)
        )
        return throttle_reason(
            candidate,
            recent,
            now=now,
            policy=policy,
            chat_recent=chat_recent,
            chat_policy=chat_rate_cap,
            chat_recent_deliveries=chat_recent_deliveries,
        )

    async def mark_sent(
        self,
        *,
        workspace_id: UUID,
        bot_id: UUID,
        delivery_id: UUID,
        worker_id: str,
        sent_at: datetime,
    ) -> bool:
        result = await self._session.execute(
            update(TelegramSignalDelivery)
            .where(
                TelegramSignalDelivery.workspace_id == workspace_id,
                TelegramSignalDelivery.bot_id == bot_id,
                TelegramSignalDelivery.id == delivery_id,
                TelegramSignalDelivery.status == "PROCESSING",
                TelegramSignalDelivery.lease_owner == worker_id,
            )
            .values(
                status="SENT",
                sent_at=sent_at,
                lease_owner=None,
                lease_expires_at=None,
                last_error_code=None,
            )
        )
        return bool(getattr(result, "rowcount", 0))

    async def renew_claim(
        self,
        *,
        workspace_id: UUID,
        bot_id: UUID,
        delivery_id: UUID,
        worker_id: str,
        lease_expires_at: datetime,
    ) -> bool:
        """Gia hạn lease ngay trước HTTP để tránh replica reclaim delivery trong lúc gửi."""
        result = await self._session.execute(
            update(TelegramSignalDelivery)
            .where(
                TelegramSignalDelivery.workspace_id == workspace_id,
                TelegramSignalDelivery.bot_id == bot_id,
                TelegramSignalDelivery.id == delivery_id,
                TelegramSignalDelivery.status == "PROCESSING",
                TelegramSignalDelivery.lease_owner == worker_id,
            )
            .values(lease_expires_at=lease_expires_at)
        )
        return bool(getattr(result, "rowcount", 0))

    async def mark_failed(
        self,
        *,
        workspace_id: UUID,
        bot_id: UUID,
        delivery_id: UUID,
        worker_id: str,
        available_at: datetime,
        error_code: str,
        max_attempts: int,
        attempts: int,
    ) -> bool:
        result = await self._session.execute(
            update(TelegramSignalDelivery)
            .where(
                TelegramSignalDelivery.workspace_id == workspace_id,
                TelegramSignalDelivery.bot_id == bot_id,
                TelegramSignalDelivery.id == delivery_id,
                TelegramSignalDelivery.status == "PROCESSING",
                TelegramSignalDelivery.lease_owner == worker_id,
            )
            .values(
                status="DEAD" if attempts >= max_attempts else "PENDING",
                available_at=available_at,
                lease_owner=None,
                lease_expires_at=None,
                last_error_code=error_code[:120],
            )
        )
        return bool(getattr(result, "rowcount", 0))

    async def mark_expired(
        self,
        *,
        workspace_id: UUID,
        bot_id: UUID,
        delivery_id: UUID,
        worker_id: str,
        error_code: str = "SIGNAL_EXPIRED_BEFORE_DELIVERY",
    ) -> bool:
        result = await self._session.execute(
            update(TelegramSignalDelivery)
            .where(
                TelegramSignalDelivery.workspace_id == workspace_id,
                TelegramSignalDelivery.bot_id == bot_id,
                TelegramSignalDelivery.id == delivery_id,
                TelegramSignalDelivery.status == "PROCESSING",
                TelegramSignalDelivery.lease_owner == worker_id,
            )
            .values(
                status="EXPIRED",
                lease_owner=None,
                lease_expires_at=None,
                last_error_code=error_code,
            )
        )
        return bool(getattr(result, "rowcount", 0))

    async def detect_lifecycle_events(
        self,
        *,
        workspace_id: UUID,
        bot_id: UUID,
        now: datetime,
        lookback: timedelta,
        max_expiry_lag: timedelta,
        limit: int = 100,
    ) -> list[DetectedSignalLifecycle]:
        """Phát hiện tín hiệu đã SENT bị mất hiệu lực (SL/ngược chiều) hoặc đã hết hạn."""
        sent_rows = list(
            await self._session.execute(
                select(
                    TelegramSignalDelivery.subscription_id,
                    FeatureSnapshotRecord.timeframe.label("timeframe"),
                    BotDecisionRecord.id.label("decision_record_id"),
                    BotDecisionRecord.workspace_id.label("decision_workspace_id"),
                    BotDecisionRecord.bot_id.label("decision_bot_id"),
                    BotDecisionRecord.status.label("decision_status"),
                    BotDecisionRecord.reason_code.label("decision_reason_code"),
                    BotDecisionRecord.decision_hash.label("decision_hash"),
                    BotDecisionRecord.payload.label("decision_payload"),
                )
                .join(
                    TelegramSignalSubscription,
                    and_(
                        TelegramSignalSubscription.workspace_id
                        == TelegramSignalDelivery.workspace_id,
                        TelegramSignalSubscription.bot_id == TelegramSignalDelivery.bot_id,
                        TelegramSignalSubscription.id == TelegramSignalDelivery.subscription_id,
                    ),
                )
                .join(
                    TelegramBinding,
                    and_(
                        TelegramBinding.workspace_id == TelegramSignalSubscription.workspace_id,
                        TelegramBinding.id == TelegramSignalSubscription.telegram_binding_id,
                        TelegramBinding.membership_id == TelegramSignalSubscription.membership_id,
                    ),
                )
                .join(
                    UserMembership,
                    and_(
                        UserMembership.workspace_id == TelegramSignalSubscription.workspace_id,
                        UserMembership.id == TelegramSignalSubscription.membership_id,
                    ),
                )
                .join(
                    BotDecisionRecord,
                    and_(
                        BotDecisionRecord.workspace_id == TelegramSignalDelivery.workspace_id,
                        BotDecisionRecord.id == TelegramSignalDelivery.decision_id,
                        BotDecisionRecord.bot_id == TelegramSignalDelivery.bot_id,
                    ),
                )
                .join(
                    FeatureSnapshotRecord,
                    and_(
                        FeatureSnapshotRecord.workspace_id == BotDecisionRecord.workspace_id,
                        FeatureSnapshotRecord.snapshot_id
                        == BotDecisionRecord.payload["feature_snapshot_id"].astext,
                    ),
                )
                .where(
                    TelegramSignalDelivery.workspace_id == workspace_id,
                    TelegramSignalDelivery.bot_id == bot_id,
                    TelegramSignalDelivery.status == "SENT",
                    TelegramSignalDelivery.sent_at >= now - lookback,
                    TelegramSignalSubscription.enabled.is_(True),
                    TelegramBinding.verified_at.is_not(None),
                    TelegramBinding.revoked_at.is_(None),
                    UserMembership.status == "ACTIVE",
                    BotDecisionRecord.status == "CANDIDATE",
                )
                .order_by(TelegramSignalDelivery.sent_at.desc())
                .limit(limit)
            )
        )
        if not sent_rows:
            return []

        parsed: list[tuple[UUID, TelegramSignalCandidate]] = []
        decision_ids: set[UUID] = set()
        for row in sent_rows:
            cand = _candidate_from_decision(
                row, str(row.timeframe), prefixed=True, include_card=False
            )
            parsed.append((row.subscription_id, cand))
            decision_ids.add(cand.decision_id)

        invalidated_decisions: set[UUID] = set()
        outcome_rows = await self._session.execute(
            select(SignalOutcomeRecord.decision_id, SignalOutcomeRecord.scored_at).where(
                SignalOutcomeRecord.workspace_id == workspace_id,
                SignalOutcomeRecord.bot_id == bot_id,
                SignalOutcomeRecord.decision_id.in_(decision_ids),
                SignalOutcomeRecord.status == "SCORED",
                SignalOutcomeRecord.invalidated.is_(True),
            )
        )
        for outcome_row in outcome_rows:
            invalidated_decisions.add(outcome_row.decision_id)

        min_signal_at = min(cand.signal_at for _, cand in parsed) - timedelta(minutes=5)
        recent_cand_rows = await self._session.execute(
            select(
                BotDecisionRecord.id,
                BotDecisionRecord.workspace_id,
                BotDecisionRecord.bot_id,
                BotDecisionRecord.status,
                BotDecisionRecord.reason_code,
                BotDecisionRecord.decision_hash,
                BotDecisionRecord.payload,
                FeatureSnapshotRecord.timeframe.label("timeframe"),
            )
            .join(
                FeatureSnapshotRecord,
                and_(
                    FeatureSnapshotRecord.workspace_id == BotDecisionRecord.workspace_id,
                    FeatureSnapshotRecord.snapshot_id
                    == BotDecisionRecord.payload["feature_snapshot_id"].astext,
                ),
            )
            .where(
                BotDecisionRecord.workspace_id == workspace_id,
                BotDecisionRecord.bot_id == bot_id,
                BotDecisionRecord.status == "CANDIDATE",
                BotDecisionRecord.created_at >= min_signal_at,
            )
        )
        newer_candidates: list[TelegramSignalCandidate] = [
            _candidate_from_decision(r, str(r.timeframe), prefixed=False, include_card=False)
            for r in recent_cand_rows
        ]
        opposing_decisions: set[UUID] = set()
        for _, cand in parsed:
            if any(
                other.decision_id != cand.decision_id
                and other.symbol == cand.symbol
                and other.timeframe == cand.timeframe
                and other.direction != cand.direction
                and cand.signal_at < other.signal_at <= cand.expires_at
                for other in newer_candidates
            ):
                opposing_decisions.add(cand.decision_id)

        existing_rows = await self._session.execute(
            select(
                TelegramSignalLifecycleNotification.subscription_id,
                TelegramSignalLifecycleNotification.decision_id,
                TelegramSignalLifecycleNotification.event_kind,
            ).where(
                TelegramSignalLifecycleNotification.workspace_id == workspace_id,
                TelegramSignalLifecycleNotification.bot_id == bot_id,
                TelegramSignalLifecycleNotification.decision_id.in_(decision_ids),
            )
        )
        existing_pairs: set[tuple[UUID, UUID, str]] = {
            (r.subscription_id, r.decision_id, str(r.event_kind)) for r in existing_rows
        }

        detected: list[DetectedSignalLifecycle] = []
        for sub_id, cand in parsed:
            has_inv = (sub_id, cand.decision_id, "INVALIDATION") in existing_pairs
            has_exp = (sub_id, cand.decision_id, "EXPIRY") in existing_pairs
            if cand.decision_id in invalidated_decisions:
                if not has_inv:
                    detected.append(
                        DetectedSignalLifecycle(
                            subscription_id=sub_id,
                            decision_id=cand.decision_id,
                            event_kind="INVALIDATION",
                            reason_code="STOP_LEVEL_BREACHED",
                            detail_vi=(
                                "Giá đã chạm mức dừng lỗ/vô hiệu hóa (SL) theo dữ liệu nến đã đóng."
                            ),
                        )
                    )
                continue
            if cand.decision_id in opposing_decisions:
                if not has_inv:
                    detected.append(
                        DetectedSignalLifecycle(
                            subscription_id=sub_id,
                            decision_id=cand.decision_id,
                            event_kind="INVALIDATION",
                            reason_code="OPPOSING_CANDIDATE",
                            detail_vi=(
                                "Xuất hiện tín hiệu ngược chiều mới trên cùng cặp/khung "
                                "trước khi tín hiệu cũ hết hạn."
                            ),
                        )
                    )
                continue
            if not has_inv and not has_exp and cand.expires_at <= now:
                if now - cand.expires_at <= max_expiry_lag:
                    detected.append(
                        DetectedSignalLifecycle(
                            subscription_id=sub_id,
                            decision_id=cand.decision_id,
                            event_kind="EXPIRY",
                            reason_code="SIGNAL_EXPIRED_AFTER_SENT",
                            detail_vi=(
                                "Tín hiệu đã quá thời điểm hết hiệu lực; không mở vị thế mới "
                                "theo thiết lập này."
                            ),
                        )
                    )
        return detected

    async def enqueue_lifecycle_notification(
        self,
        *,
        workspace_id: UUID,
        bot_id: UUID,
        subscription_id: UUID,
        decision_id: UUID,
        event_kind: SignalLifecycleKind,
        reason_code: str,
        detail_vi: str,
        available_at: datetime,
    ) -> UUID | None:
        return await self._session.scalar(
            insert(TelegramSignalLifecycleNotification)
            .values(
                id=uuid4(),
                workspace_id=workspace_id,
                bot_id=bot_id,
                subscription_id=subscription_id,
                decision_id=decision_id,
                event_kind=event_kind,
                reason_code=reason_code[:80],
                detail_vi=detail_vi[:300],
                status="PENDING",
                attempts=0,
                available_at=available_at,
                created_at=available_at,
            )
            .on_conflict_do_nothing(constraint="uq_telegram_signal_lifecycle_event")
            .returning(TelegramSignalLifecycleNotification.id)
        )

    async def claim_one_lifecycle(
        self,
        *,
        workspace_id: UUID,
        bot_id: UUID,
        worker_id: str,
        now: datetime,
        lease_duration: timedelta,
        max_attempts: int,
        throttle: SignalThrottlePolicy | None = None,
    ) -> SignalLifecycleClaim | None:
        query = (
            select(
                TelegramSignalLifecycleNotification,
                TelegramSignalSubscription.telegram_chat_id,
                TelegramSignalSubscription.delivery_policy.label("delivery_policy"),
                TelegramBinding.signal_thread_id.label("signal_thread_id"),
                BotDecisionRecord.id.label("decision_record_id"),
                BotDecisionRecord.workspace_id.label("decision_workspace_id"),
                BotDecisionRecord.bot_id.label("decision_bot_id"),
                BotDecisionRecord.status.label("decision_status"),
                BotDecisionRecord.reason_code.label("decision_reason_code"),
                BotDecisionRecord.decision_hash.label("decision_hash"),
                BotDecisionRecord.payload.label("decision_payload"),
                FeatureSnapshotRecord.timeframe.label("timeframe"),
            )
            .join(
                TelegramSignalSubscription,
                and_(
                    TelegramSignalSubscription.workspace_id
                    == TelegramSignalLifecycleNotification.workspace_id,
                    TelegramSignalSubscription.bot_id == TelegramSignalLifecycleNotification.bot_id,
                    TelegramSignalSubscription.id
                    == TelegramSignalLifecycleNotification.subscription_id,
                ),
            )
            .join(
                TelegramBinding,
                and_(
                    TelegramBinding.workspace_id == TelegramSignalSubscription.workspace_id,
                    TelegramBinding.id == TelegramSignalSubscription.telegram_binding_id,
                    TelegramBinding.membership_id == TelegramSignalSubscription.membership_id,
                ),
            )
            .join(
                UserMembership,
                and_(
                    UserMembership.workspace_id == TelegramSignalSubscription.workspace_id,
                    UserMembership.id == TelegramSignalSubscription.membership_id,
                ),
            )
            .join(
                BotDecisionRecord,
                and_(
                    BotDecisionRecord.workspace_id
                    == TelegramSignalLifecycleNotification.workspace_id,
                    BotDecisionRecord.id == TelegramSignalLifecycleNotification.decision_id,
                    BotDecisionRecord.bot_id == TelegramSignalLifecycleNotification.bot_id,
                ),
            )
            .join(
                FeatureSnapshotRecord,
                and_(
                    FeatureSnapshotRecord.workspace_id == BotDecisionRecord.workspace_id,
                    FeatureSnapshotRecord.snapshot_id
                    == BotDecisionRecord.payload["feature_snapshot_id"].astext,
                ),
            )
            .where(
                TelegramSignalLifecycleNotification.workspace_id == workspace_id,
                TelegramSignalLifecycleNotification.bot_id == bot_id,
                TelegramSignalSubscription.enabled.is_(True),
                TelegramSignalLifecycleNotification.attempts < max_attempts,
                TelegramSignalLifecycleNotification.available_at <= now,
                or_(
                    TelegramSignalLifecycleNotification.status == "PENDING",
                    and_(
                        TelegramSignalLifecycleNotification.status == "PROCESSING",
                        TelegramSignalLifecycleNotification.lease_expires_at <= now,
                    ),
                ),
                TelegramBinding.verified_at.is_not(None),
                TelegramBinding.revoked_at.is_(None),
                UserMembership.status == "ACTIVE",
                BotDecisionRecord.status == "CANDIDATE",
            )
            .order_by(
                TelegramSignalLifecycleNotification.available_at,
                TelegramSignalLifecycleNotification.created_at,
            )
            .limit(1)
            .with_for_update(of=TelegramSignalLifecycleNotification, skip_locked=True)
        )
        result = (await self._session.execute(query)).first()
        if result is None:
            return None
        row: TelegramSignalLifecycleNotification = result[0]
        chat_id = int(result.telegram_chat_id)
        thread_id = int(result.signal_thread_id) if result.signal_thread_id is not None else None
        cand = _candidate_from_decision(
            result, str(result.timeframe), prefixed=True, include_card=False
        )
        kind: SignalLifecycleKind = "INVALIDATION" if row.event_kind == "INVALIDATION" else "EXPIRY"
        event = SignalLifecycleEvent(
            decision_id=cand.decision_id,
            symbol=cand.symbol,
            direction=cand.direction,
            timeframe=cand.timeframe,
            strategy_id=cand.strategy_id,
            strategy_release_id=cand.strategy_release_id,
            reference_price=cand.reference_price,
            signal_at=cand.signal_at,
            expires_at=cand.expires_at,
            event_kind=kind,
            reason_code=row.reason_code,
            detail_vi=row.detail_vi,
            occurred_at=row.created_at or now,
        )
        policy = TelegramDeliveryPolicy.from_dict(
            getattr(result, "delivery_policy", None), fallback=throttle
        )
        suppressed_reason: str | None = None
        if not policy.allows_notification_type(kind):
            row.status = "FILTERED"
            suppressed_reason = SUPPRESSED_NOTIFICATION_TYPE
        elif policy.is_quiet_at(now):
            row.status = "SUPPRESSED"
            suppressed_reason = SUPPRESSED_QUIET_HOURS
        if suppressed_reason is not None:
            row.last_error_code = suppressed_reason
            row.lease_owner = None
            row.lease_expires_at = None
            return SignalLifecycleClaim(
                notification_id=row.id,
                subscription_id=row.subscription_id,
                bot_id=row.bot_id,
                decision_id=row.decision_id,
                attempts=row.attempts,
                chat_id=chat_id,
                event=event,
                filtered=True,
                suppressed_reason=suppressed_reason,
                thread_id=thread_id,
            )
        row.status = "PROCESSING"
        row.attempts += 1
        row.lease_owner = worker_id
        row.lease_expires_at = now + lease_duration
        return SignalLifecycleClaim(
            notification_id=row.id,
            subscription_id=row.subscription_id,
            bot_id=row.bot_id,
            decision_id=row.decision_id,
            attempts=row.attempts,
            chat_id=chat_id,
            event=event,
            thread_id=thread_id,
        )

    async def mark_lifecycle_sent(
        self,
        *,
        workspace_id: UUID,
        bot_id: UUID,
        notification_id: UUID,
        worker_id: str,
        sent_at: datetime,
    ) -> bool:
        result = await self._session.execute(
            update(TelegramSignalLifecycleNotification)
            .where(
                TelegramSignalLifecycleNotification.workspace_id == workspace_id,
                TelegramSignalLifecycleNotification.bot_id == bot_id,
                TelegramSignalLifecycleNotification.id == notification_id,
                TelegramSignalLifecycleNotification.status == "PROCESSING",
                TelegramSignalLifecycleNotification.lease_owner == worker_id,
            )
            .values(
                status="SENT",
                sent_at=sent_at,
                lease_owner=None,
                lease_expires_at=None,
                last_error_code=None,
            )
        )
        return bool(getattr(result, "rowcount", 0))

    async def renew_lifecycle_claim(
        self,
        *,
        workspace_id: UUID,
        bot_id: UUID,
        notification_id: UUID,
        worker_id: str,
        lease_expires_at: datetime,
    ) -> bool:
        result = await self._session.execute(
            update(TelegramSignalLifecycleNotification)
            .where(
                TelegramSignalLifecycleNotification.workspace_id == workspace_id,
                TelegramSignalLifecycleNotification.bot_id == bot_id,
                TelegramSignalLifecycleNotification.id == notification_id,
                TelegramSignalLifecycleNotification.status == "PROCESSING",
                TelegramSignalLifecycleNotification.lease_owner == worker_id,
            )
            .values(lease_expires_at=lease_expires_at)
        )
        return bool(getattr(result, "rowcount", 0))

    async def mark_lifecycle_failed(
        self,
        *,
        workspace_id: UUID,
        bot_id: UUID,
        notification_id: UUID,
        worker_id: str,
        available_at: datetime,
        error_code: str,
        max_attempts: int,
        attempts: int,
    ) -> bool:
        result = await self._session.execute(
            update(TelegramSignalLifecycleNotification)
            .where(
                TelegramSignalLifecycleNotification.workspace_id == workspace_id,
                TelegramSignalLifecycleNotification.bot_id == bot_id,
                TelegramSignalLifecycleNotification.id == notification_id,
                TelegramSignalLifecycleNotification.status == "PROCESSING",
                TelegramSignalLifecycleNotification.lease_owner == worker_id,
            )
            .values(
                status="DEAD" if attempts >= max_attempts else "PENDING",
                available_at=available_at,
                lease_owner=None,
                lease_expires_at=None,
                last_error_code=error_code[:120],
            )
        )
        return bool(getattr(result, "rowcount", 0))


def _candidate_from_decision(
    row: Any,
    timeframe: str,
    *,
    prefixed: bool = False,
    decision: BotDecision | None = None,
    include_card: bool = True,
) -> TelegramSignalCandidate:
    """Xác minh decision hash/cột trước khi dựng thông báo; thiếu lineage thì từ chối."""
    decision = decision or _verified_decision(row, prefixed=prefixed)
    if decision.candidate_json is None:
        raise ValueError("Chỉ candidate đã lưu mới có thể thành thông báo tín hiệu.")
    payload = json.loads(decision.candidate_json)
    return TelegramSignalCandidate(
        decision_id=decision.decision_id,
        symbol=str(payload["symbol"]),
        direction=str(payload["direction"]).upper(),
        timeframe=timeframe,
        strategy_id=str(payload["strategy_id"]),
        strategy_release_id=str(payload["strategy_release_id"]),
        reference_price=Decimal(str(payload["reference_price"])),
        signal_at=datetime.fromisoformat(str(payload["signal_at"]).replace("Z", "+00:00")),
        expires_at=datetime.fromisoformat(str(payload["expires_at"]).replace("Z", "+00:00")),
        reason_code=str(payload["reason_code"]),
        detail_vi=str(payload["detail_vi"]),
        invalidation=None,
        card=_signal_card(payload, decision) if include_card else None,
    )


def _signal_card(payload: dict[str, Any], decision: BotDecision) -> dict[str, Any] | None:
    """Thẻ tín hiệu SIG-3 từ candidate + checklist của quyết định đã xác minh hash."""
    from trading_bot.domain.strategy.signal_card import SignalCardError, build_signal_card

    checklist: list[Any] = []
    if decision.checklist_json is not None:
        checklist = list(json.loads(decision.checklist_json).get("items") or [])
    try:
        return build_signal_card(payload, checklist=checklist)
    except SignalCardError, KeyError, TypeError, ValueError:
        # Không đủ dữ liệu hoặc thang giá sai hướng: không gửi thẻ, chỉ gửi phần cơ bản.
        return None


def _verified_decision(row: Any, *, prefixed: bool = False) -> BotDecision:
    """Xác minh hash quyết định và các cột vật lý trước khi đọc candidate payload."""
    payload = row.decision_payload if prefixed else row.payload
    decision_hash = row.decision_hash
    decision = BotDecision.from_payload(payload, decision_hash)
    row_id = row.decision_record_id if prefixed else row.id
    row_workspace_id = row.decision_workspace_id if prefixed else row.workspace_id
    row_bot_id = row.decision_bot_id if prefixed else row.bot_id
    row_status = row.decision_status if prefixed else row.status
    row_reason_code = row.decision_reason_code if prefixed else row.reason_code
    if (
        decision.decision_id != row_id
        or decision.workspace_id != row_workspace_id
        or decision.bot_id != row_bot_id
        or decision.status.value != row_status
        or decision.reason_code != row_reason_code
        or decision.candidate_json is None
    ):
        raise ValueError("Candidate columns không khớp payload/hash quyết định.")
    return decision


def _payload_dedup_key(payload: Any) -> str | None:
    """Khóa gộp từ payload quyết định đã lưu; payload lạ thì bỏ qua (không chặn vì nó)."""
    if isinstance(payload, str):
        payload = json.loads(payload)
    candidate = payload.get("candidate") if isinstance(payload, dict) else None
    if not isinstance(candidate, dict):
        return None
    try:
        return signal_dedup_key(
            symbol=str(candidate["symbol"]),
            direction=str(candidate["direction"]),
            strategy_id=str(candidate["strategy_id"]),
            strategy_release_id=str(candidate["strategy_release_id"]),
        )
    except KeyError:
        return None
