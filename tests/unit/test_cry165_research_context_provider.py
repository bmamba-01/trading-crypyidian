"""Kiểm thử CRY-165 (WP-05H): As-of Research Context Provider cho DecisionSnapshot."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from trading_bot.application.research_context_provider import (
    AsOfResearchContextProvider,
    ResearchContextStatus,
    evaluate_research_context_readiness,
)
from trading_bot.domain.research.catalyst import parse_catalyst_item

PUB = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
OBS = datetime(2026, 12, 11, 12, 1, tzinfo=UTC)
AVAIL = datetime(2026, 12, 11, 12, 2, tzinfo=UTC)


def _sample_cpi(
    *, source_id: str = "S1_NEWS", rev_id: str = "rev-1", available_at: datetime = AVAIL
):
    raw = "BLS Consumer Price Index release at 08:30 ET."
    return parse_catalyst_item(
        source_id=source_id,
        source_revision_id=rev_id,
        source_policy_id="pol-1",
        title="US CPI",
        raw_text=raw,
        raw_event_time="2026-12-11T08:30:00",
        source_timezone="America/New_York",
        published_at=PUB,
        observed_at=OBS,
        available_at=available_at,
        start_offset=0,
        end_offset=len(raw),
    )


def test_deterministic_as_of_context_and_blackout_window() -> None:
    """Replay cùng input/version cho cùng content_hash và tính đúng blackout quanh event_at."""
    ev = _sample_cpi()
    provider = AsOfResearchContextProvider(expected_source_ids=("S1_NEWS",))
    # event_at = 2026-12-11 13:30 UTC; quyết định lúc 13:15 UTC nằm trong cửa sổ -30m..+60m.
    decision_time = datetime(2026, 12, 11, 13, 15, tzinfo=UTC)

    snap1 = provider.build_context(decision_time=decision_time, events=(ev,))
    snap2 = provider.build_context(decision_time=decision_time, events=(ev,))
    assert snap1 == snap2
    assert snap1.status is ResearchContextStatus.READY
    assert snap1.macro_blackout is True
    assert snap1.macro_is_fresh is True
    assert snap1.macro_evidence_ids == (ev.event_id,)
    assert snap1.macro_evidence_available_at == AVAIL
    assert snap1.macro_evidence_available_at <= decision_time

    kwargs = snap1.to_decision_snapshot_kwargs()
    assert kwargs["macro_blackout"] is True
    assert kwargs["macro_evidence_ids"] == (ev.event_id,)

    readiness = evaluate_research_context_readiness(snap1)
    assert readiness["ready"] is True
    assert readiness["execution_enabled"] is False


def test_late_revision_stale_low_coverage_and_takedown_fail_closed() -> None:
    """Revision trễ không lọt replay; stale/low coverage/unavailable/takedown trả UNKNOWN."""
    ev = _sample_cpi()
    provider = AsOfResearchContextProvider(
        expected_source_ids=("S1_NEWS", "S2_CALENDAR"),
        freshness_ttl=timedelta(hours=2),
        min_coverage_ratio=1.0,
    )

    # 1. Trước available_at -> chưa có dữ liệu as-of.
    early = provider.build_context(
        decision_time=AVAIL - timedelta(seconds=1),
        events=(ev,),
    )
    assert early.status is ResearchContextStatus.UNKNOWN_UNAVAILABLE
    assert early.macro_blackout is None
    assert early.macro_is_fresh is False
    assert early.macro_evidence_ids == ()

    # 2. Thiếu S2_CALENDAR -> coverage 0.5 < 1.0 -> UNKNOWN_LOW_COVERAGE.
    low_cov = provider.build_context(
        decision_time=AVAIL + timedelta(minutes=10),
        events=(ev,),
    )
    assert low_cov.status is ResearchContextStatus.UNKNOWN_LOW_COVERAGE
    assert low_cov.coverage_ratio == 0.5
    assert low_cov.macro_blackout is None
    assert evaluate_research_context_readiness(low_cov)["ready"] is False

    # 3. Đủ coverage nhưng quá TTL -> UNKNOWN_STALE.
    ev2 = _sample_cpi(source_id="S2_CALENDAR", rev_id="rev-2")
    stale = provider.build_context(
        decision_time=AVAIL + timedelta(hours=3),
        events=(ev, ev2),
    )
    assert stale.status is ResearchContextStatus.UNKNOWN_STALE
    assert stale.macro_blackout is None
    assert stale.macro_is_fresh is False

    # 4. Revoke / takedown -> REVOKED, không còn cấp dữ liệu.
    revoked = provider.build_context(
        decision_time=AVAIL + timedelta(minutes=10),
        events=(ev,),
        revoked_revision_ids={"rev-1"},
    )
    assert revoked.status is ResearchContextStatus.REVOKED
    assert revoked.macro_evidence_ids == ()
    assert revoked.macro_blackout is None

    # 5. Nguồn không khả dụng -> UNKNOWN_UNAVAILABLE.
    unavail = provider.build_context(
        decision_time=AVAIL + timedelta(minutes=10),
        events=(ev, ev2),
        source_available=False,
    )
    assert unavail.status is ResearchContextStatus.UNKNOWN_UNAVAILABLE
    assert unavail.macro_blackout is None
