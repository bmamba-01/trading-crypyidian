"""Schema và bộ phân tích tất định cho sự kiện news/macro catalyst từ nguồn S1 (WP-05D / CRY-161).

Module thuần domain (không I/O, không sinh lệnh giao dịch): chỉ cung cấp feature/circuit policy
có kiểm soát điểm thời gian (point-in-time), chống lookahead, prompt injection và mơ hồ DST.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

EXTRACTOR_VERSION = "wp05d-deterministic-v1"
SCHEMA_VERSION = "catalyst-event-v1"
MAX_EVIDENCE_EXCERPT_CHARS = 240

# Từ khóa injection / chỉ thị lệnh bị chặn tuyệt đối ở tầng ingest.
_PROMPT_INJECTION_RE = re.compile(
    r"(?i)(ignore\s+previous\s+instructions|system\s+prompt|tool_call"
    r"|<\s*script\b|execute\s+order|place\s+market\s+(?:buy|sell))"
)
_AMBIGUOUS_TZ_ABBR = frozenset({"EST", "CST", "MST", "PST", "EDT", "CDT", "MDT", "PDT", "IST"})
_CATALYST_KEYWORDS: tuple[tuple[re.Pattern[str], CatalystType], ...] = ()


class CatalystType(StrEnum):
    """Phân loại sự kiện catalyst vĩ mô/tin tức."""

    CPI = "CPI"
    FOMC = "FOMC"
    NFP = "NFP"
    ETF_FLOW = "ETF_FLOW"
    EXCHANGE_INCIDENT = "EXCHANGE_INCIDENT"
    REGULATORY = "REGULATORY"
    MACRO_OTHER = "MACRO_OTHER"
    UNKNOWN = "UNKNOWN"


class CatalystReviewStatus(StrEnum):
    """Trạng thái kiểm duyệt của bản ghi catalyst."""

    ACCEPTED = "ACCEPTED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    UNKNOWN = "UNKNOWN"
    REJECTED_TAKEDOWN = "REJECTED_TAKEDOWN"


class CatalystReasonCode(StrEnum):
    """Mã lý do phân loại khi trích xuất hoặc kiểm duyệt."""

    OK = "OK"
    AMBIGUOUS_TIMEZONE_OR_DST = "AMBIGUOUS_TIMEZONE_OR_DST"
    INVALID_OFFSET = "INVALID_OFFSET"
    PROMPT_INJECTION_DETECTED = "PROMPT_INJECTION_DETECTED"
    CONFLICTING_EVENT_TIME = "CONFLICTING_EVENT_TIME"
    LATE_CORRECTION = "LATE_CORRECTION"
    PARSE_ERROR = "PARSE_ERROR"
    TAKEDOWN_REVOKED = "TAKEDOWN_REVOKED"


_CATALYST_RULES: tuple[tuple[re.Pattern[str], CatalystType], ...] = (
    (re.compile(r"(?i)\b(?:cpi|consumer\s+price\s+index)\b"), CatalystType.CPI),
    (re.compile(r"(?i)\b(?:fomc|federal\s+open\s+market|fed\s+rate)\b"), CatalystType.FOMC),
    (re.compile(r"(?i)\b(?:nfp|nonfarm\s+payroll|employment\s+situation)\b"), CatalystType.NFP),
    (re.compile(r"(?i)\b(?:etf\s+flow|spot\s+bitcoin\s+etf|sec\s+etf)\b"), CatalystType.ETF_FLOW),
    (
        re.compile(r"(?i)\b(?:exchange\s+outage|withdrawal\s+halt|trading\s+halt)\b"),
        CatalystType.EXCHANGE_INCIDENT,
    ),
    (re.compile(r"(?i)\b(?:sec|cftc|mica|lawsuit|enforcement)\b"), CatalystType.REGULATORY),
)


@dataclass(frozen=True, slots=True)
class MacroCatalystEvent:
    """Sự kiện macro/news đã chuẩn hóa point-in-time, tách biệt hoàn toàn khỏi phát lệnh."""

    event_id: str
    source_id: str
    source_revision_id: str
    source_policy_id: str
    catalyst_type: CatalystType
    title: str
    event_at: datetime | None
    source_timezone: str
    published_at: datetime
    observed_at: datetime
    available_at: datetime
    evidence_start_offset: int
    evidence_end_offset: int
    evidence_excerpt: str
    extractor_version: str
    schema_version: str
    confidence: float
    review_status: CatalystReviewStatus
    reason_code: CatalystReasonCode

    @property
    def can_use_for_policy(self) -> bool:
        """Chỉ dùng cho feature/circuit policy khi đã ACCEPTED và có mốc event_at hợp lệ."""
        return (
            self.review_status is CatalystReviewStatus.ACCEPTED
            and self.event_at is not None
            and self.catalyst_type is not CatalystType.UNKNOWN
        )


def _ensure_aware(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} bắt buộc phải có timezone.")
    return value.astimezone(UTC)


def _deterministic_event_id(
    *,
    source_id: str,
    source_revision_id: str,
    catalyst_type: CatalystType,
    start_offset: int,
    end_offset: int,
    event_at: datetime | None,
) -> str:
    raw = (
        f"{source_id}:{source_revision_id}:{catalyst_type.value}:"
        f"{start_offset}:{end_offset}:{event_at.isoformat() if event_at else 'none'}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _classify_catalyst(text: str) -> CatalystType:
    for pattern, kind in _CATALYST_RULES:
        if pattern.search(text):
            return kind
    return CatalystType.UNKNOWN


def _parse_wall_time_strict(raw_wall_time: str, timezone_name: str) -> tuple[datetime | None, bool]:
    """Chuyển đổi wall time theo IANA timezone; trả `(None, True)` nếu DST/zone mơ hồ."""
    tz_clean = timezone_name.strip()
    if not tz_clean or tz_clean.upper() in _AMBIGUOUS_TZ_ABBR:
        return None, True
    try:
        zone = ZoneInfo(tz_clean)
    except ZoneInfoNotFoundError:
        return None, True

    try:
        parsed = datetime.fromisoformat(raw_wall_time.strip())
    except ValueError:
        return None, False

    if parsed.tzinfo is not None:
        return parsed.astimezone(UTC), False

    dt0 = parsed.replace(tzinfo=zone, fold=0)
    dt1 = parsed.replace(tzinfo=zone, fold=1)
    # Kiểm tra giờ lặp khi lùi DST (ambiguous wall time).
    if dt0.utcoffset() != dt1.utcoffset():
        return None, True
    # Kiểm tra giờ biến mất khi tiến DST (non-existent wall time).
    roundtrip = dt0.astimezone(UTC).astimezone(zone).replace(tzinfo=None)
    if roundtrip != parsed:
        return None, True
    return dt0.astimezone(UTC), False


def parse_catalyst_item(
    *,
    source_id: str,
    source_revision_id: str,
    source_policy_id: str,
    title: str,
    raw_text: str,
    raw_event_time: str,
    source_timezone: str,
    published_at: datetime,
    observed_at: datetime,
    available_at: datetime,
    start_offset: int,
    end_offset: int,
    is_late_correction: bool = False,
) -> MacroCatalystEvent:
    """Phân tích tất định bản tin nguồn S1; mọi bất thường chuyển ``UNKNOWN``/``NEEDS_REVIEW``."""
    pub_utc = _ensure_aware(published_at, "published_at")
    obs_utc = _ensure_aware(observed_at, "observed_at")
    avail_utc = _ensure_aware(available_at, "available_at")
    clean_title = title.strip()[:160]

    def _fail(
        status: CatalystReviewStatus,
        reason: CatalystReasonCode,
        *,
        safe_excerpt: str = "",
        c_type: CatalystType = CatalystType.UNKNOWN,
    ) -> MacroCatalystEvent:
        ev_id = _deterministic_event_id(
            source_id=source_id,
            source_revision_id=source_revision_id,
            catalyst_type=c_type,
            start_offset=max(0, start_offset),
            end_offset=max(0, end_offset),
            event_at=None,
        )
        return MacroCatalystEvent(
            event_id=ev_id,
            source_id=source_id,
            source_revision_id=source_revision_id,
            source_policy_id=source_policy_id,
            catalyst_type=c_type,
            title=clean_title,
            event_at=None,
            source_timezone=source_timezone,
            published_at=pub_utc,
            observed_at=obs_utc,
            available_at=avail_utc,
            evidence_start_offset=start_offset,
            evidence_end_offset=end_offset,
            evidence_excerpt=safe_excerpt[:MAX_EVIDENCE_EXCERPT_CHARS],
            extractor_version=EXTRACTOR_VERSION,
            schema_version=SCHEMA_VERSION,
            confidence=0.0,
            review_status=status,
            reason_code=reason,
        )

    if _PROMPT_INJECTION_RE.search(raw_text) or _PROMPT_INJECTION_RE.search(clean_title):
        return _fail(
            CatalystReviewStatus.UNKNOWN,
            CatalystReasonCode.PROMPT_INJECTION_DETECTED,
        )

    if start_offset < 0 or end_offset <= start_offset or end_offset > len(raw_text):
        return _fail(
            CatalystReviewStatus.NEEDS_REVIEW,
            CatalystReasonCode.INVALID_OFFSET,
        )

    excerpt = raw_text[start_offset:end_offset].strip()[:MAX_EVIDENCE_EXCERPT_CHARS]
    c_type = _classify_catalyst(f"{clean_title} {excerpt}")
    event_at, ambiguous_tz = _parse_wall_time_strict(raw_event_time, source_timezone)
    if ambiguous_tz:
        return _fail(
            CatalystReviewStatus.UNKNOWN,
            CatalystReasonCode.AMBIGUOUS_TIMEZONE_OR_DST,
            safe_excerpt=excerpt,
            c_type=c_type,
        )
    if event_at is None:
        return _fail(
            CatalystReviewStatus.NEEDS_REVIEW,
            CatalystReasonCode.PARSE_ERROR,
            safe_excerpt=excerpt,
            c_type=c_type,
        )
    if c_type is CatalystType.UNKNOWN:
        return _fail(
            CatalystReviewStatus.UNKNOWN,
            CatalystReasonCode.PARSE_ERROR,
            safe_excerpt=excerpt,
            c_type=CatalystType.UNKNOWN,
        )

    status = (
        CatalystReviewStatus.NEEDS_REVIEW if is_late_correction else CatalystReviewStatus.ACCEPTED
    )
    reason = CatalystReasonCode.LATE_CORRECTION if is_late_correction else CatalystReasonCode.OK
    confidence = 0.5 if is_late_correction else 0.95
    return MacroCatalystEvent(
        event_id=_deterministic_event_id(
            source_id=source_id,
            source_revision_id=source_revision_id,
            catalyst_type=c_type,
            start_offset=start_offset,
            end_offset=end_offset,
            event_at=event_at,
        ),
        source_id=source_id,
        source_revision_id=source_revision_id,
        source_policy_id=source_policy_id,
        catalyst_type=c_type,
        title=clean_title,
        event_at=event_at,
        source_timezone=source_timezone,
        published_at=pub_utc,
        observed_at=obs_utc,
        available_at=avail_utc,
        evidence_start_offset=start_offset,
        evidence_end_offset=end_offset,
        evidence_excerpt=excerpt,
        extractor_version=EXTRACTOR_VERSION,
        schema_version=SCHEMA_VERSION,
        confidence=confidence,
        review_status=status,
        reason_code=reason,
    )


def resolve_conflicting_catalysts(
    events: Sequence[MacroCatalystEvent],
) -> tuple[MacroCatalystEvent, ...]:
    """Hạ cấp sang NEEDS_REVIEW nếu cùng (source_id, catalyst_type, title) có mâu thuẫn event_at."""
    times_by_key: dict[tuple[str, CatalystType, str], set[datetime | None]] = {}
    for ev in events:
        key = (ev.source_id, ev.catalyst_type, ev.title.lower())
        times_by_key.setdefault(key, set()).add(ev.event_at)

    resolved: list[MacroCatalystEvent] = []
    for ev in events:
        key = (ev.source_id, ev.catalyst_type, ev.title.lower())
        if len(times_by_key[key]) > 1 and ev.review_status is CatalystReviewStatus.ACCEPTED:
            resolved.append(
                replace(
                    ev,
                    review_status=CatalystReviewStatus.NEEDS_REVIEW,
                    reason_code=CatalystReasonCode.CONFLICTING_EVENT_TIME,
                    confidence=0.0,
                )
            )
        else:
            resolved.append(ev)
    return tuple(resolved)


def is_eligible_for_replay(
    event: MacroCatalystEvent,
    *,
    decision_time: datetime,
    revoked_revision_ids: Iterable[str] = (),
) -> bool:
    """Point-in-time gate: chặn late event sau decision_time và revision đã bị takedown."""
    dt_utc = _ensure_aware(decision_time, "decision_time")
    if event.source_revision_id in set(revoked_revision_ids):
        return False
    if event.available_at > dt_utc:
        return False
    return event.can_use_for_policy


def apply_takedown_to_events(
    events: Sequence[MacroCatalystEvent],
    *,
    revoked_revision_ids: Iterable[str],
) -> tuple[MacroCatalystEvent, ...]:
    """Cập nhật trạng thái REJECTED_TAKEDOWN cho mọi event thuộc revision bị thu hồi."""
    revoked = set(revoked_revision_ids)
    updated: list[MacroCatalystEvent] = []
    for ev in events:
        if ev.source_revision_id in revoked:
            updated.append(
                replace(
                    ev,
                    review_status=CatalystReviewStatus.REJECTED_TAKEDOWN,
                    reason_code=CatalystReasonCode.TAKEDOWN_REVOKED,
                    confidence=0.0,
                )
            )
        else:
            updated.append(ev)
    return tuple(updated)


def to_policy_metadata(
    events: Sequence[MacroCatalystEvent],
    *,
    decision_time: datetime,
    revoked_revision_ids: Iterable[str] = (),
) -> Mapping[str, object]:
    """Xuất metadata policy an toàn (chỉ sự kiện đủ điều kiện tại decision_time)."""
    eligible = [
        ev
        for ev in events
        if is_eligible_for_replay(
            ev, decision_time=decision_time, revoked_revision_ids=revoked_revision_ids
        )
    ]
    return {
        "schema_version": SCHEMA_VERSION,
        "extractor_version": EXTRACTOR_VERSION,
        "eligible_count": len(eligible),
        "event_ids": [ev.event_id for ev in eligible],
        "source_revision_ids": sorted({ev.source_revision_id for ev in eligible}),
    }
