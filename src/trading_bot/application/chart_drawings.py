"""Dịch vụ lưu và đồng bộ bản vẽ biểu đồ cá nhân theo workspace + thành viên (CRY-226 / CK-8)."""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from trading_bot.adapters.database.models.chart_drawing_entities import ChartDrawingRecord
from trading_bot.auth.policy import Principal

MAX_CHART_DRAWINGS = 200
MAX_DRAWING_TEXT_LENGTH = 120
MAX_DRAWING_ID_LENGTH = 40
_ALLOWED_TYPES = frozenset({"trendline", "hline", "ray", "rect", "text", "fib"})
_TWO_POINT_TYPES = frozenset({"trendline", "ray", "rect", "fib"})
_SYMBOL_RE = re.compile(r"^[A-Z0-9_-]{2,40}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def normalize_chart_symbol(symbol: str) -> str:
    """Chuẩn hóa và kiểm tra mã giao dịch hợp lệ cho bảng chart_drawing."""
    cleaned = (symbol or "").strip().upper()
    if not _SYMBOL_RE.match(cleaned):
        raise ValueError("Mã giao dịch không hợp lệ.")
    return cleaned


def _finite_float(value: object, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} phải là số hợp lệ.")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{label} phải là số hữu hạn.")
    return number


def sanitize_chart_drawings(raw: object) -> list[dict[str, Any]]:
    """Kiểm tra cấu trúc, giới hạn số lượng và loại bỏ mọi nội dung HTML/script."""
    if not isinstance(raw, list):
        raise ValueError("Danh sách bản vẽ phải là mảng JSON.")
    if len(raw) > MAX_CHART_DRAWINGS:
        raise ValueError(f"Mỗi mã chỉ được lưu tối đa {MAX_CHART_DRAWINGS} hình vẽ.")

    sanitized: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError("Mỗi hình vẽ phải là đối tượng JSON.")
        drawing_type = item.get("type")
        if not isinstance(drawing_type, str) or drawing_type not in _ALLOWED_TYPES:
            raise ValueError("Loại hình vẽ không được hỗ trợ.")
        raw_points = item.get("points")
        needed = 2 if drawing_type in _TWO_POINT_TYPES else 1
        if not isinstance(raw_points, list) or len(raw_points) != needed:
            raise ValueError(f"Hình {drawing_type} cần đúng {needed} điểm tọa độ.")

        points: list[dict[str, float]] = []
        for point in raw_points:
            if not isinstance(point, dict):
                raise ValueError("Điểm tọa độ phải là đối tượng.")
            t_val = _finite_float(point.get("time"), label="time")
            p_val = _finite_float(point.get("price"), label="price")
            if p_val <= 0:
                raise ValueError("Giá phải lớn hơn 0.")
            points.append({"time": t_val, "price": p_val})

        raw_id = item.get("id")
        if raw_id is None or not isinstance(raw_id, str) or not raw_id.strip():
            drawing_id = f"d-{index}"
        else:
            drawing_id = raw_id.strip()[:MAX_DRAWING_ID_LENGTH]
            if "<" in drawing_id or ">" in drawing_id or _CONTROL_RE.search(drawing_id):
                raise ValueError("Mã hình vẽ chứa ký tự không hợp lệ.")

        entry: dict[str, Any] = {
            "id": drawing_id,
            "type": drawing_type,
            "points": points,
        }
        if drawing_type == "text":
            raw_text = item.get("text", "")
            if not isinstance(raw_text, str):
                raise ValueError("Nội dung ghi chú phải là chuỗi.")
            if "<" in raw_text or ">" in raw_text or _CONTROL_RE.search(raw_text):
                raise ValueError("Nội dung ghi chú không được chứa thẻ HTML hoặc ký tự điều khiển.")
            entry["text"] = raw_text[:MAX_DRAWING_TEXT_LENGTH]
        sanitized.append(entry)
    return sanitized


class ChartDrawingService:
    """Đọc và lưu bản vẽ cá nhân trên PostgreSQL dưới RLS workspace + membership."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def _set_rls_scope(self, session: AsyncSession, principal: Principal) -> None:
        await session.execute(
            text("SELECT set_config('app.workspace_id', :ws, true)"),
            {"ws": str(principal.workspace_id)},
        )
        await session.execute(
            text("SELECT set_config('app.actor_membership_id', :mid, true)"),
            {"mid": str(principal.membership_id)},
        )

    async def get_drawings(
        self, principal: Principal, *, symbol: str
    ) -> dict[str, Any]:
        """Lấy danh sách hình vẽ đã lưu cho thành viên hiện tại theo mã."""
        normalized_symbol = normalize_chart_symbol(symbol)
        async with self._sessions() as session, session.begin():
            await self._set_rls_scope(session, principal)
            record = await session.scalar(
                select(ChartDrawingRecord).where(
                    ChartDrawingRecord.workspace_id == principal.workspace_id,
                    ChartDrawingRecord.membership_id == principal.membership_id,
                    ChartDrawingRecord.symbol == normalized_symbol,
                )
            )
            if record is None:
                return {"symbol": normalized_symbol, "drawings": [], "updated_at": None}
            return {
                "symbol": normalized_symbol,
                "drawings": list(record.drawings),
                "updated_at": record.updated_at.astimezone(UTC).isoformat(),
            }

    async def save_drawings(
        self,
        principal: Principal,
        *,
        symbol: str,
        drawings: object,
    ) -> dict[str, Any]:
        """Lưu (upsert) toàn bộ danh sách hình vẽ cho thành viên hiện tại theo mã."""
        normalized_symbol = normalize_chart_symbol(symbol)
        cleaned = sanitize_chart_drawings(drawings)
        now = datetime.now(UTC)
        async with self._sessions() as session, session.begin():
            await self._set_rls_scope(session, principal)
            stmt = (
                pg_insert(ChartDrawingRecord)
                .values(
                    id=uuid4(),
                    workspace_id=principal.workspace_id,
                    membership_id=principal.membership_id,
                    symbol=normalized_symbol,
                    drawings=cleaned,
                    updated_at=now,
                )
                .on_conflict_do_update(
                    constraint="uq_chart_drawing_scope_symbol",
                    set_={"drawings": cleaned, "updated_at": now},
                )
                .returning(ChartDrawingRecord.updated_at)
            )
            saved_at = await session.scalar(stmt)
        ts = saved_at if isinstance(saved_at, datetime) else now
        return {
            "symbol": normalized_symbol,
            "drawings": cleaned,
            "updated_at": ts.astimezone(UTC).isoformat(),
        }


__all__ = [
    "MAX_CHART_DRAWINGS",
    "MAX_DRAWING_TEXT_LENGTH",
    "ChartDrawingService",
    "normalize_chart_symbol",
    "sanitize_chart_drawings",
]
