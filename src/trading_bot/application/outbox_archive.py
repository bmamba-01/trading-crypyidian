"""Archiver idempotent cho event outbox không yêu cầu side effect nghiệp vụ."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from trading_bot.application.outbox import OutboxRepository
from trading_bot.application.outbox_consumers import (
    ARCHIVE_CONSUMER_NAME,
    ARCHIVE_ONLY_EVENT_TYPES,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ArchiveOnlyBatchResult:
    """Kết quả một lượt archive theo đúng workspace."""

    claimed: int
    archived: int
    receipts_created: int
    retried: int
    dead_lettered: int


class ArchiveOnlyOutboxConsumer:
    """Ghi receipt cho event archive-only mà không đọc hoặc phát payload ra ngoài."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        workspace_id: UUID,
        worker_id: str,
        tick_seconds: float = 5.0,
        lease_duration: timedelta = timedelta(minutes=2),
        max_attempts: int = 8,
        batch_size: int = 100,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if not worker_id.strip():
            raise ValueError("worker_id không được để trống")
        if tick_seconds <= 0 or max_attempts < 1 or batch_size < 1:
            raise ValueError("Cấu hình archive worker không hợp lệ")
        if lease_duration.total_seconds() <= 0:
            raise ValueError("lease_duration phải lớn hơn 0")
        self._sessions = session_factory
        self._workspace_id = workspace_id
        self._worker_id = worker_id
        self._tick_seconds = tick_seconds
        self._lease_duration = lease_duration
        self._max_attempts = max_attempts
        self._batch_size = batch_size
        self._clock = clock

    async def process_once(self) -> ArchiveOnlyBatchResult:
        """Claim và acknowledge bằng một transaction workspace-scoped."""
        now = self._clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("clock phải trả thời gian có timezone")

        async with self._sessions() as session, session.begin():
            await session.execute(
                text("SELECT set_config('app.workspace_id', :workspace_id, true)"),
                {"workspace_id": str(self._workspace_id)},
            )
            outbox = OutboxRepository(session)
            dead_lettered = await outbox.dead_letter_exhausted(
                workspace_id=self._workspace_id,
                now=now,
                max_attempts=self._max_attempts,
                limit=self._batch_size,
                event_types=ARCHIVE_ONLY_EVENT_TYPES,
            )
            events = await outbox.claim_ready(
                workspace_id=self._workspace_id,
                worker_id=self._worker_id,
                now=now,
                lease_duration=self._lease_duration,
                max_attempts=self._max_attempts,
                limit=self._batch_size,
                event_types=ARCHIVE_ONLY_EVENT_TYPES,
            )
            receipts_created = retried = newly_dead_lettered = 0
            for event in events:
                try:
                    async with session.begin_nested():
                        created = await outbox.acknowledge(
                            workspace_id=self._workspace_id,
                            event_id=event.id,
                            worker_id=self._worker_id,
                            consumer_name=ARCHIVE_CONSUMER_NAME,
                            now=now,
                        )
                    receipts_created += int(created)
                except Exception as error:
                    status = await outbox.record_failure(
                        workspace_id=self._workspace_id,
                        event_id=event.id,
                        worker_id=self._worker_id,
                        now=now,
                        error=error,
                        max_attempts=self._max_attempts,
                    )
                    retried += status == "PENDING"
                    newly_dead_lettered += status == "DEAD"

        return ArchiveOnlyBatchResult(
            claimed=len(events),
            archived=len(events) - retried - newly_dead_lettered,
            receipts_created=receipts_created,
            retried=retried,
            dead_lettered=dead_lettered + newly_dead_lettered,
        )

    async def run(self, stopping: asyncio.Event) -> None:
        """Poll cho tới shutdown; lỗi DB được thử lại ở tick sau mà không ghi payload vào log."""
        while not stopping.is_set():
            try:
                result = await self.process_once()
            except Exception as error:
                logger.warning(
                    "Outbox archive worker chưa xử lý được batch; workspace=%s error_code=%s",
                    self._workspace_id,
                    type(error).__name__,
                )
                result = None
            if result is not None and result.claimed >= self._batch_size:
                continue
            try:
                await asyncio.wait_for(stopping.wait(), timeout=self._tick_seconds)
            except TimeoutError:
                pass


__all__ = ["ArchiveOnlyBatchResult", "ArchiveOnlyOutboxConsumer"]
