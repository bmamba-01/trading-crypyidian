"""Dịch vụ quản lý bảng giờ killzone ICT & cửa sổ macro theo workspace (có version + audit)."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from trading_bot.application.outbox import UnitOfWork
from trading_bot.auth.policy import Permission, Principal, authorize
from trading_bot.domain.market.ict import (
    DEFAULT_KILLZONES,
    DEFAULT_MACRO_HOURS,
    KILLZONE_TABLE_VERSION,
    KillzoneDefinition,
    killzone_table_hash,
    parse_killzone_table,
    serialize_killzone_table,
)


class KillzoneScheduleError(Exception):
    """Lỗi nghiệp vụ hoặc phân quyền khi đọc/cập nhật bảng giờ killzone ICT."""

    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        self.message = message
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class KillzoneScheduleState:
    """Trạng thái bảng giờ killzone hiệu lực của workspace kèm phiên bản và mã băm."""

    workspace_id: UUID
    revision: int
    version: str
    table_hash: str
    definitions: tuple[KillzoneDefinition, ...]
    macro_hours: tuple[int, ...]
    updated_at: datetime | None = None

    def as_dict(self) -> dict[str, Any]:
        payload = serialize_killzone_table(self.definitions, version=self.version)
        payload["revision"] = self.revision
        payload["table_hash"] = self.table_hash
        payload["macro_hours"] = list(self.macro_hours)
        payload["updated_at"] = self.updated_at.isoformat() if self.updated_at else None
        return payload


def _extract_macro_hours(definitions: Sequence[KillzoneDefinition]) -> tuple[int, ...]:
    hours = sorted({item.start.hour for item in definitions if item.kind == "macro"})
    return tuple(hours)


class KillzoneScheduleService:
    """Lưu và cập nhật bảng giờ killzone ICT + cửa sổ macro ``xx:50–xx:10`` có version & audit."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession] | None = None,
        *,
        state_path: Path | None = None,
        unit_of_work: Callable[..., Any] = UnitOfWork,
    ) -> None:
        self._sessions = sessions
        self._state_path = state_path
        self._unit_of_work = unit_of_work
        self._by_workspace: dict[UUID, KillzoneScheduleState] = {}
        self._load_from_disk()

    def _default_state(self, workspace_id: UUID) -> KillzoneScheduleState:
        return KillzoneScheduleState(
            workspace_id=workspace_id,
            revision=0,
            version=KILLZONE_TABLE_VERSION,
            table_hash=killzone_table_hash(DEFAULT_KILLZONES, version=KILLZONE_TABLE_VERSION),
            definitions=DEFAULT_KILLZONES,
            macro_hours=DEFAULT_MACRO_HOURS,
            updated_at=None,
        )

    def _load_from_disk(self) -> None:
        if self._state_path is None or not self._state_path.exists():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        for ws_key, entry in raw.items():
            try:
                workspace_id = UUID(str(ws_key))
                revision = int(entry.get("revision", 1))
                version = str(entry.get("version") or f"{KILLZONE_TABLE_VERSION}.r{revision}")
                defs = parse_killzone_table(entry.get("definitions", []))
                macro_hours = _extract_macro_hours(defs)
                updated_raw = entry.get("updated_at")
                updated_at = datetime.fromisoformat(updated_raw) if updated_raw else None
                self._by_workspace[workspace_id] = KillzoneScheduleState(
                    workspace_id=workspace_id,
                    revision=revision,
                    version=version,
                    table_hash=killzone_table_hash(defs, version=version),
                    definitions=defs,
                    macro_hours=macro_hours,
                    updated_at=updated_at,
                )
            except (TypeError, ValueError):
                continue

    def _persist_to_disk(self) -> None:
        if self._state_path is None:
            return
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {str(ws_id): state.as_dict() for ws_id, state in self._by_workspace.items()}
        self._state_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def get_for_workspace(self, workspace_id: UUID) -> KillzoneScheduleState:
        """Lấy bảng giờ killzone hiện tại của workspace (rơi về mặc định nếu chưa chỉnh)."""
        return self._by_workspace.get(workspace_id) or self._default_state(workspace_id)

    async def update_for_workspace(
        self,
        principal: Principal,
        *,
        rows: Sequence[Mapping[str, Any]],
        macro_hours: Sequence[int],
        reason: str,
    ) -> KillzoneScheduleState:
        """Cập nhật bảng giờ killzone và giờ macro, tăng version và ghi audit."""
        if not authorize(principal, Permission.SETTINGS_WRITE):
            raise KillzoneScheduleError(403, "Bạn không có quyền chỉnh sửa bảng giờ killzone ICT.")
        cleaned_reason = reason.strip()
        if not 3 <= len(cleaned_reason) <= 300:
            raise KillzoneScheduleError(422, "Lý do thay đổi cần 3–300 ký tự.")
        try:
            definitions = parse_killzone_table(rows, macro_hours=macro_hours)
        except ValueError as exc:
            raise KillzoneScheduleError(422, str(exc)) from exc

        current = self.get_for_workspace(principal.workspace_id)
        next_revision = current.revision + 1
        next_version = f"{KILLZONE_TABLE_VERSION}.r{next_revision}"
        next_hash = killzone_table_hash(definitions, version=next_version)
        now = datetime.now(UTC)
        next_state = KillzoneScheduleState(
            workspace_id=principal.workspace_id,
            revision=next_revision,
            version=next_version,
            table_hash=next_hash,
            definitions=definitions,
            macro_hours=_extract_macro_hours(definitions),
            updated_at=now,
        )

        if self._sessions is not None:
            async with self._unit_of_work(
                self._sessions,
                workspace_id=principal.workspace_id,
                actor_membership_id=principal.membership_id,
            ) as unit:
                unit.record_audit(
                    action="ict_killzone_table.update",
                    target_type="ict_killzone_table",
                    target_id=principal.workspace_id,
                    reason=cleaned_reason,
                    before_state=current.as_dict(),
                    after_state=next_state.as_dict(),
                )

        self._by_workspace[principal.workspace_id] = next_state
        self._persist_to_disk()
        return next_state
