"""Ca sử dụng lịch sự kiện kinh tế (CK-10): đọc theo workspace, thêm/sửa/xóa mềm có audit.

Quyền: đọc cần ``workspace:read``; ghi cần ``settings:write`` (owner, strategy_admin, …). Mỗi lần
ghi tạo một ``audit_event`` (before/after hash) trong **cùng** transaction với thay đổi dữ liệu.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from trading_bot.adapters.database.repositories.economic_calendar import (
    EconomicCalendarRepository,
    event_dict,
)
from trading_bot.application.macro_calendar_state import load_macro_fetches
from trading_bot.application.outbox import UnitOfWork
from trading_bot.auth.policy import Permission, Principal, authorize
from trading_bot.domain.market.economic_calendar import EconomicEventInput
from trading_bot.domain.research.macro_calendar import (
    BEA_SOURCE_ID,
    FOMC_SOURCE_ID,
    MACRO_SOURCE_IDS,
    MAX_FETCH_AGE,
    PFEI_SOURCE_ID,
)

_MACRO_SOURCE_LABELS = {
    FOMC_SOURCE_ID: "FED / FOMC (Lãi suất Mỹ)",
    BEA_SOURCE_ID: "BEA (GDP & PCE Mỹ)",
    PFEI_SOURCE_ID: "OMB PFEI (CPI, Việc làm, PPI, Bán lẻ)",
}


class EconomicCalendarError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        self.message = message
        super().__init__(message)


class EconomicCalendarService:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        unit_of_work: Callable[..., Any] = UnitOfWork,
        repository: Callable[[Any], Any] = EconomicCalendarRepository,
    ) -> None:
        self._sessions = sessions
        self._unit_of_work = unit_of_work
        self._repository = repository

    def _require(self, principal: Principal, permission: Permission) -> None:
        if not authorize(principal, permission):
            raise EconomicCalendarError(403, "Bạn không có quyền với lịch sự kiện.")

    async def list_between(
        self, principal: Principal, *, start: datetime, end: datetime
    ) -> list[dict[str, Any]]:
        self._require(principal, Permission.WORKSPACE_READ)
        async with self._unit_of_work(
            self._sessions,
            workspace_id=principal.workspace_id,
            actor_membership_id=principal.membership_id,
            snapshot_read_only=True,
        ) as unit:
            events: list[dict[str, Any]] = await self._repository(unit.session).list_between(
                workspace_id=principal.workspace_id, start=start, end=end
            )
        return events

    async def list_macro_calendar(
        self,
        principal: Principal,
        *,
        start: datetime,
        end: datetime,
        as_of: datetime | None = None,
    ) -> dict[str, Any]:
        """Đọc lịch vĩ mô tự động (FOMC, BEA, PFEI) đã lưu trong ``macro_calendar_fetch``."""
        self._require(principal, Permission.WORKSPACE_READ)
        now = as_of or datetime.now(UTC)
        async with self._unit_of_work(
            self._sessions,
            workspace_id=principal.workspace_id,
            actor_membership_id=principal.membership_id,
            snapshot_read_only=True,
        ) as unit:
            fetches = await load_macro_fetches(
                unit.session, workspace_id=principal.workspace_id, as_of=now
            )
        by_source = {fetch.source_id: fetch for fetch in fetches}
        sources: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        for source_id in MACRO_SOURCE_IDS:
            fetch = by_source.get(source_id)
            label = _MACRO_SOURCE_LABELS.get(source_id, source_id)
            if fetch is None:
                sources.append(
                    {
                        "source_id": source_id,
                        "label": label,
                        "status": "missing",
                        "fetched_at": None,
                        "event_count": 0,
                    }
                )
                continue
            is_fresh = (now - fetch.fetched_at) <= MAX_FETCH_AGE
            sources.append(
                {
                    "source_id": source_id,
                    "label": label,
                    "status": "fresh" if is_fresh else "stale",
                    "fetched_at": fetch.fetched_at.astimezone(UTC).isoformat(),
                    "event_count": len(fetch.events),
                }
            )
            for item in fetch.events:
                if start <= item.scheduled_at <= end:
                    events.append(
                        {
                            "source_id": source_id,
                            "source_label": label,
                            "key": item.key,
                            "title": item.title,
                            "region": "US",
                            "impact": "HIGH" if item.high_impact else "MEDIUM",
                            "event_at": item.scheduled_at.astimezone(UTC).isoformat(),
                        }
                    )
        events.sort(key=lambda row: row["event_at"])
        return {"sources": sources, "events": events}

    async def around(
        self, principal: Principal, *, now: datetime, days: int = 7
    ) -> list[dict[str, Any]]:
        """Sự kiện trong ±``days`` ngày quanh ``now`` (cho bảng Entry và tab Tin & Lịch)."""
        return await self.list_between(
            principal, start=now - timedelta(days=days), end=now + timedelta(days=days)
        )

    async def create(
        self, principal: Principal, data: EconomicEventInput, *, reason: str | None = None
    ) -> dict[str, Any]:
        self._require(principal, Permission.SETTINGS_WRITE)
        async with self._unit_of_work(
            self._sessions,
            workspace_id=principal.workspace_id,
            actor_membership_id=principal.membership_id,
        ) as unit:
            row = await self._repository(unit.session).create(
                workspace_id=principal.workspace_id,
                membership_id=principal.membership_id,
                data=data,
            )
            unit.record_audit(
                action="economic_event.create",
                target_type="economic_event",
                target_id=row.id,
                reason=reason,
                after_state=data.as_state(),
            )
            return event_dict(row)

    async def update(
        self,
        principal: Principal,
        event_id: UUID,
        data: EconomicEventInput,
        *,
        reason: str | None = None,
    ) -> None:
        self._require(principal, Permission.SETTINGS_WRITE)
        async with self._unit_of_work(
            self._sessions,
            workspace_id=principal.workspace_id,
            actor_membership_id=principal.membership_id,
        ) as unit:
            repository = self._repository(unit.session)
            row = await repository.get_for_update(
                workspace_id=principal.workspace_id, event_id=event_id
            )
            if row is None:
                raise EconomicCalendarError(404, "Không tìm thấy sự kiện.")
            before = EconomicEventInput(
                row.title, row.region, row.impact, row.event_at, row.note
            ).as_state()
            await repository.update(row, data)
            unit.record_audit(
                action="economic_event.update",
                target_type="economic_event",
                target_id=event_id,
                reason=reason,
                before_state=before,
                after_state=data.as_state(),
            )

    async def delete(
        self, principal: Principal, event_id: UUID, *, reason: str | None = None
    ) -> None:
        self._require(principal, Permission.SETTINGS_WRITE)
        async with self._unit_of_work(
            self._sessions,
            workspace_id=principal.workspace_id,
            actor_membership_id=principal.membership_id,
        ) as unit:
            repository = self._repository(unit.session)
            row = await repository.get_for_update(
                workspace_id=principal.workspace_id, event_id=event_id
            )
            if row is None:
                raise EconomicCalendarError(404, "Không tìm thấy sự kiện.")
            before = EconomicEventInput(
                row.title, row.region, row.impact, row.event_at, row.note
            ).as_state()
            await repository.soft_delete(row)
            unit.record_audit(
                action="economic_event.delete",
                target_type="economic_event",
                target_id=event_id,
                reason=reason,
                before_state=before,
            )
