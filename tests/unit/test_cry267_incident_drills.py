"""Kiểm thử CRY-267 (OPS07B): runbook theo triệu chứng và 6 kịch bản diễn tập outage."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from trading_bot.observability.incident_drills import OutageScenario, run_outage_drill
from trading_bot.observability.redaction import contains_secret_canary


def test_ops07b_runbook_covers_all_six_scenarios_and_structure() -> None:
    """Runbook tiếng Việt phải đủ 6 kịch bản DRILL-01..06 và đủ 5 mục chuẩn."""
    runbook_path = Path("docs/operations/ops07b-incident-drills-runbook.md")
    text = runbook_path.read_text(encoding="utf-8")
    for code in ("DRILL-01", "DRILL-02", "DRILL-03", "DRILL-04", "DRILL-05", "DRILL-06"):
        assert code in text
    for heading in ("Triệu chứng", "Kiểm tra", "Thao tác an toàn", "Phục hồi", "Bằng chứng"):
        assert heading in text


@pytest.mark.parametrize("scenario", list(OutageScenario))
def test_run_outage_drill_produces_ops07e_evidence_without_leaking_secrets(
    scenario: OutageScenario,
) -> None:
    """Mỗi drill đo detection/recovery, sinh alert có correlation và che sạch secret canary."""
    canary = f"SECRET-CANARY-{scenario.value}"
    record = run_outage_drill(
        scenario,
        owner_role="owner",
        started_at=datetime(2026, 12, 11, 10, 0, tzinfo=UTC),
        detection_seconds=15,
        recovery_seconds=40,
        follow_up="Cập nhật dossier OPS07E và kiểm tra lại trong 24h.",
        secret_canary=canary,
    )
    assert record.detection_seconds == 15
    assert record.recovery_seconds == 40
    assert record.breaker_cleared_by_single_ping is False
    assert len(record.alerts_triggered) >= 1
    assert all(a.correlation_id == record.correlation_id for a in record.alerts_triggered)
    assert not contains_secret_canary(record.event_log, (canary,))
    ops07e = record.to_ops07e_entry()
    assert ops07e["scenario"] == scenario.value
    assert ops07e["evidence_hash"] == record.evidence_hash


def test_run_outage_drill_rejects_single_ping_breaker_clear() -> None:
    """Không cho phép nghiệm thu drill nếu breaker bị clear chỉ bởi health ping đơn lẻ."""
    with pytest.raises(ValueError, match="health ping"):
        run_outage_drill(
            OutageScenario.DB_CONTROL_PLANE,
            owner_role="owner",
            started_at=datetime(2026, 12, 11, 10, 0, tzinfo=UTC),
            detection_seconds=10,
            recovery_seconds=20,
            follow_up="Kiểm tra breaker.",
            breaker_cleared_by_single_ping=True,
        )
