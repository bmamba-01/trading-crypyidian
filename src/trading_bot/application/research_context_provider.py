"""As-of Research Context Provider cho DecisionSnapshot (WP-05H / CRY-165)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from trading_bot.domain.research.catalyst import (
    MacroCatalystEvent,
    is_eligible_for_replay,
)


class ResearchContextStatus(StrEnum):
    """Trạng thái sẵn sàng của ngữ cảnh nghiên cứu tại mốc ``decision_time``."""

    READY = "READY"
    UNKNOWN_STALE = "UNKNOWN_STALE"
    UNKNOWN_LOW_COVERAGE = "UNKNOWN_LOW_COVERAGE"
    UNKNOWN_UNAVAILABLE = "UNKNOWN_UNAVAILABLE"
    REVOKED = "REVOKED"


@dataclass(frozen=True, slots=True)
class ResearchContextSnapshot:
    """Ngữ cảnh nghiên cứu bất biến truyền vào ``DecisionSnapshot`` (không tự bật execution)."""

    decision_time: datetime
    status: ResearchContextStatus
    macro_blackout: bool | None
    macro_evidence_ids: tuple[str, ...]
    macro_evidence_available_at: datetime | None
    macro_is_fresh: bool
    source_revision_ids: tuple[str, ...]
    coverage_ratio: float
    content_hash: str

    def to_decision_snapshot_kwargs(self) -> dict[str, Any]:
        """Trả về tham số tương thích trực tiếp với ``build_decision_snapshot_from_bars``."""
        return {
            "macro_blackout": self.macro_blackout,
            "macro_evidence_ids": self.macro_evidence_ids,
            "macro_evidence_available_at": self.macro_evidence_available_at,
            "macro_is_fresh": self.macro_is_fresh,
        }


def _snapshot_hash(
    *,
    decision_time: datetime,
    status: ResearchContextStatus,
    macro_blackout: bool | None,
    evidence_ids: tuple[str, ...],
    available_at: datetime | None,
    revision_ids: tuple[str, ...],
) -> str:
    payload = {
        "decision_time": decision_time.astimezone(UTC).isoformat(),
        "status": status.value,
        "macro_blackout": macro_blackout,
        "evidence_ids": list(evidence_ids),
        "available_at": available_at.astimezone(UTC).isoformat() if available_at else None,
        "revision_ids": list(revision_ids),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class AsOfResearchContextProvider:
    """Tổng hợp as-of các sự kiện catalyst S1 theo điểm thời gian, độ tươi, độ phủ & takedown."""

    def __init__(
        self,
        *,
        expected_source_ids: Iterable[str] = (),
        freshness_ttl: timedelta = timedelta(hours=24),
        min_coverage_ratio: float = 1.0,
        blackout_before: timedelta = timedelta(minutes=30),
        blackout_after: timedelta = timedelta(minutes=60),
    ) -> None:
        if freshness_ttl <= timedelta(0):
            raise ValueError("freshness_ttl phải dương.")
        if not 0.0 <= min_coverage_ratio <= 1.0:
            raise ValueError("min_coverage_ratio phải trong [0.0, 1.0].")
        self._expected_sources = frozenset(s.strip() for s in expected_source_ids if s.strip())
        self._freshness_ttl = freshness_ttl
        self._min_coverage_ratio = min_coverage_ratio
        self._blackout_before = blackout_before
        self._blackout_after = blackout_after

    def build_context(
        self,
        *,
        decision_time: datetime,
        events: Sequence[MacroCatalystEvent],
        revoked_revision_ids: Iterable[str] = (),
        source_available: bool = True,
    ) -> ResearchContextSnapshot:
        """Tạo ``ResearchContextSnapshot`` tất định; không rò rỉ dữ liệu sau ``decision_time``."""
        if decision_time.tzinfo is None or decision_time.utcoffset() is None:
            raise ValueError("decision_time phải có timezone.")
        dt_utc = decision_time.astimezone(UTC)
        revoked = frozenset(revoked_revision_ids)

        if not source_available:
            return self._unknown(
                dt_utc, status=ResearchContextStatus.UNKNOWN_UNAVAILABLE, coverage_ratio=0.0
            )

        eligible = tuple(
            sorted(
                (
                    ev
                    for ev in events
                    if is_eligible_for_replay(
                        ev, decision_time=dt_utc, revoked_revision_ids=revoked
                    )
                ),
                key=lambda item: item.event_id,
            )
        )

        # Kiểm tra xem có nguồn nào bị mất toàn bộ do takedown/revocation không.
        seen_revoked = any(ev.source_revision_id in revoked for ev in events)
        if not eligible:
            status = (
                ResearchContextStatus.REVOKED
                if seen_revoked
                else ResearchContextStatus.UNKNOWN_UNAVAILABLE
            )
            return self._unknown(dt_utc, status=status, coverage_ratio=0.0)

        covered_sources = {ev.source_id for ev in eligible}
        if self._expected_sources:
            coverage_ratio = len(covered_sources & self._expected_sources) / len(
                self._expected_sources
            )
        else:
            coverage_ratio = 1.0

        if coverage_ratio < self._min_coverage_ratio:
            return self._unknown(
                dt_utc,
                status=ResearchContextStatus.UNKNOWN_LOW_COVERAGE,
                coverage_ratio=coverage_ratio,
            )

        latest_available = max(ev.available_at.astimezone(UTC) for ev in eligible)
        if dt_utc - latest_available > self._freshness_ttl:
            return self._unknown(
                dt_utc,
                status=ResearchContextStatus.UNKNOWN_STALE,
                coverage_ratio=coverage_ratio,
                available_at=latest_available,
            )

        macro_blackout = any(
            (ev.event_at.astimezone(UTC) - self._blackout_before)
            <= dt_utc
            <= (ev.event_at.astimezone(UTC) + self._blackout_after)
            for ev in eligible
            if ev.event_at is not None
        )
        evidence_ids = tuple(ev.event_id for ev in eligible)
        revision_ids = tuple(sorted({ev.source_revision_id for ev in eligible}))
        return ResearchContextSnapshot(
            decision_time=dt_utc,
            status=ResearchContextStatus.READY,
            macro_blackout=macro_blackout,
            macro_evidence_ids=evidence_ids,
            macro_evidence_available_at=latest_available,
            macro_is_fresh=True,
            source_revision_ids=revision_ids,
            coverage_ratio=coverage_ratio,
            content_hash=_snapshot_hash(
                decision_time=dt_utc,
                status=ResearchContextStatus.READY,
                macro_blackout=macro_blackout,
                evidence_ids=evidence_ids,
                available_at=latest_available,
                revision_ids=revision_ids,
            ),
        )

    def _unknown(
        self,
        dt_utc: datetime,
        *,
        status: ResearchContextStatus,
        coverage_ratio: float,
        available_at: datetime | None = None,
    ) -> ResearchContextSnapshot:
        return ResearchContextSnapshot(
            decision_time=dt_utc,
            status=status,
            macro_blackout=None,
            macro_evidence_ids=(),
            macro_evidence_available_at=available_at,
            macro_is_fresh=False,
            source_revision_ids=(),
            coverage_ratio=coverage_ratio,
            content_hash=_snapshot_hash(
                decision_time=dt_utc,
                status=status,
                macro_blackout=None,
                evidence_ids=(),
                available_at=available_at,
                revision_ids=(),
            ),
        )


def evaluate_research_context_readiness(snapshot: ResearchContextSnapshot) -> dict[str, object]:
    """Đánh giá readiness độ tươi/độ phủ của research context (không tự bật execution/LIVE)."""
    return {
        "ready": snapshot.status is ResearchContextStatus.READY,
        "status": snapshot.status.value,
        "macro_is_fresh": snapshot.macro_is_fresh,
        "coverage_ratio": snapshot.coverage_ratio,
        "execution_enabled": False,
    }
