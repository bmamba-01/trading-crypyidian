"""Kiểm thử catalog phân loại và consumer lưu trữ chỉ đọc của CRY-238."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from trading_bot.adapters.database.repositories.live_monitor import LiveMonitorRepository
from trading_bot.adapters.database.repositories.operational_telemetry import (
    OperationalTelemetryRepository,
)
from trading_bot.application import outbox_archive
from trading_bot.application.operational_alert_outbox import OPERATIONAL_ALERT_EVENT_TYPES
from trading_bot.application.outbox import OutboxRepository
from trading_bot.application.outbox_catalog import (
    ARCHIVE_ONLY_OUTBOX_CONSUMER,
    ARCHIVE_ONLY_OUTBOX_EVENT_TYPES,
    OUTBOX_EVENT_CATALOG,
    OutboxEventDisposition,
    outbox_event_policy,
)
from trading_bot.observability.security_alerts import SecurityAlertType


def test_catalog_assigns_each_event_type_to_one_explicit_owner() -> None:
    assert OUTBOX_EVENT_CATALOG
    assert len(OUTBOX_EVENT_CATALOG) == len(set(OUTBOX_EVENT_CATALOG))
    assert all(outbox_event_policy(event_type) is not None for event_type in OUTBOX_EVENT_CATALOG)
    assert outbox_event_policy("signal.evidence.recorded.v1").consumer_name == "bot-evidence-fanout"
    assert outbox_event_policy("research.rights_changed.v1").consumer_name == (
        "wp06.dataset-rights-eligibility.v1"
    )
    for event_type in OPERATIONAL_ALERT_EVENT_TYPES:
        policy = outbox_event_policy(event_type)
        assert policy is not None
        if event_type in ARCHIVE_ONLY_OUTBOX_EVENT_TYPES:
            assert policy.disposition is OutboxEventDisposition.ARCHIVE_ONLY
        else:
            assert policy.disposition is OutboxEventDisposition.BUSINESS


def test_archive_only_allowlist_covers_paper_audit_and_security_event_sources() -> None:
    expected = {
        "paper.account.seeded",
        "paper.order_intent.accepted",
        "paper.order_intent.cancelled",
        "paper.order_intent.expired",
        "paper.order_intent.unknown",
        "paper.fill.recorded",
        "paper.exit_fill.recorded",
        "paper.position.transition",
        "paper.trade.closed",
        "bot.created",
        "bot.config.draft_created",
        "bot.config.draft_updated",
        "bot.config.published",
        "bot.config.rolled_back",
        "member.role_updated",
        *(event_type.value for event_type in SecurityAlertType),
    }
    assert expected <= ARCHIVE_ONLY_OUTBOX_EVENT_TYPES
    assert all(
        outbox_event_policy(event_type).consumer_name == ARCHIVE_ONLY_OUTBOX_CONSUMER
        for event_type in expected
    )


def test_new_or_unknown_event_type_stays_unclassified() -> None:
    assert outbox_event_policy("future.unreviewed.event.v9") is None


class _Transaction:
    async def __aenter__(self) -> _Transaction:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None


class _Session:
    def __init__(self) -> None:
        self.scope: object | None = None

    def begin(self) -> _Transaction:
        return _Transaction()

    def begin_nested(self) -> _Transaction:
        return _Transaction()

    async def execute(self, _statement: object, params: dict[str, object]) -> None:
        self.scope = params["workspace_id"]


class _SessionContext:
    def __init__(self, session: _Session) -> None:
        self.session = session

    async def __aenter__(self) -> _Session:
        return self.session

    async def __aexit__(self, *_args: object) -> None:
        return None


class _OutboxStub:
    def __init__(self, events: list[SimpleNamespace], *, fail_ack_once: bool = False) -> None:
        self.events = events
        self.claim: dict[str, object] | None = None
        self.acknowledgements: list[dict[str, object]] = []
        self.fail_ack_once = fail_ack_once
        self.failures: list[dict[str, object]] = []

    async def claim_ready(self, **kwargs: object) -> list[SimpleNamespace]:
        self.claim = dict(kwargs)
        allowed = set(kwargs["event_types"])  # type: ignore[arg-type]
        return [event for event in self.events if event.event_type in allowed]

    async def acknowledge(self, **kwargs: object) -> bool:
        if self.fail_ack_once:
            self.fail_ack_once = False
            raise TimeoutError("synthetic receipt write failure")
        self.acknowledgements.append(dict(kwargs))
        return True

    async def dead_letter_exhausted(self, **_kwargs: object) -> int:
        return 0

    async def record_failure(self, **kwargs: object) -> str:
        self.failures.append(dict(kwargs))
        return "PENDING"


@pytest.mark.asyncio
async def test_archive_consumer_claims_only_allowlisted_types_and_records_receipts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid4()
    now = datetime(2026, 12, 10, 12, tzinfo=UTC)
    known = SimpleNamespace(id=uuid4(), event_type="paper.trade.closed")
    unknown = SimpleNamespace(id=uuid4(), event_type="future.unreviewed.event.v9")
    repository = _OutboxStub([known, unknown])
    session = _Session()
    monkeypatch.setattr(outbox_archive, "OutboxRepository", lambda _session: repository)
    consumer = outbox_archive.ArchiveOnlyOutboxConsumer(
        lambda: _SessionContext(session),  # type: ignore[arg-type]
        workspace_id=workspace_id,
        worker_id="archive-test-worker",
        clock=lambda: now,
    )

    result = await consumer.process_once()

    assert result.claimed == 1
    assert result.archived == 1
    assert repository.claim is not None
    assert set(repository.claim["event_types"]) == ARCHIVE_ONLY_OUTBOX_EVENT_TYPES
    assert repository.claim["workspace_id"] == workspace_id
    assert repository.acknowledgements == [
        {
            "workspace_id": workspace_id,
            "event_id": known.id,
            "worker_id": "archive-test-worker",
            "consumer_name": ARCHIVE_ONLY_OUTBOX_CONSUMER,
            "now": now,
        }
    ]
    assert session.scope == str(workspace_id)


@pytest.mark.asyncio
async def test_archive_consumer_routes_ack_failure_to_outbox_retry_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = uuid4()
    now = datetime(2026, 12, 10, 12, tzinfo=UTC)
    event = SimpleNamespace(id=uuid4(), event_type="paper.trade.closed")
    repository = _OutboxStub([event], fail_ack_once=True)
    monkeypatch.setattr(outbox_archive, "OutboxRepository", lambda _session: repository)
    consumer = outbox_archive.ArchiveOnlyOutboxConsumer(
        lambda: _SessionContext(_Session()),  # type: ignore[arg-type]
        workspace_id=workspace_id,
        worker_id="archive-retry-worker",
        clock=lambda: now,
    )

    result = await consumer.process_once()

    assert result.claimed == 1
    assert result.archived == 0
    assert result.retried == 1
    assert result.dead_lettered == 0
    assert repository.failures[0]["workspace_id"] == workspace_id
    assert repository.failures[0]["event_id"] == event.id
    assert repository.failures[0]["max_attempts"] == 8
    assert not repository.acknowledgements


def test_registry_dispositions_are_disjoint() -> None:
    archive_types = {
        event_type
        for event_type, policy in OUTBOX_EVENT_CATALOG.items()
        if policy.disposition is OutboxEventDisposition.ARCHIVE_ONLY
    }
    assert archive_types == ARCHIVE_ONLY_OUTBOX_EVENT_TYPES
    assert all(
        outbox_event_policy(event_type).disposition is OutboxEventDisposition.ARCHIVE_ONLY
        for event_type in archive_types
    )


class _TelemetryResult:
    def mappings(self) -> _TelemetryResult:
        return self

    def one(self) -> dict[str, object]:
        return {
            "pending": 4,
            "oldest_pending_at": datetime(2026, 12, 10, 11, 58, tzinfo=UTC),
            "unclassified_pending": 2,
            "retrying": 1,
            "processing": 1,
            "dead_lettered": 3,
        }


class _TelemetrySession:
    def __init__(self) -> None:
        self.sql = ""
        self.params: dict[str, object] = {}

    async def execute(self, statement: object, params: dict[str, object]) -> _TelemetryResult:
        self.sql = str(statement)
        self.params = params
        return _TelemetryResult()


@pytest.mark.asyncio
async def test_live_monitor_uses_scoped_aggregate_and_exposes_retry_states() -> None:
    workspace_id = uuid4()
    session = _TelemetrySession()
    repository = LiveMonitorRepository(session)  # type: ignore[arg-type]

    stats = await repository.outbox_stats(workspace_id=workspace_id)

    assert "wp01e_outbox_telemetry" in session.sql
    assert session.params["workspace_id"] == workspace_id
    assert set(session.params["managed_event_types"]) == set(OUTBOX_EVENT_CATALOG)
    assert stats == {
        "pending": 4,
        "oldest": datetime(2026, 12, 10, 11, 58, tzinfo=UTC),
        "unconsumed_pending": 2,
        "retrying": 1,
        "processing": 1,
        "dead_lettered": 3,
    }


@pytest.mark.asyncio
async def test_runtime_breaker_lag_counts_unknown_pending_events_without_admin_function() -> None:
    workspace_id = uuid4()
    oldest = datetime(2026, 12, 10, 11, 58, tzinfo=UTC)

    class Session:
        statement = ""
        params: dict[str, object] = {}

        async def scalar(self, statement: object, params: dict[str, object]) -> datetime:
            self.statement = str(statement)
            self.params = params
            return oldest

    session = Session()
    repository = OperationalTelemetryRepository(session)  # type: ignore[arg-type]
    lag = await repository._load_outbox_lag_seconds(
        workspace_id=workspace_id,
        as_of=datetime(2026, 12, 10, 12, tzinfo=UTC),
    )

    assert lag == 120
    assert "wp01e_outbox_telemetry" not in session.statement
    assert "event_type" not in session.statement
    assert session.params == {"workspace_id": workspace_id}


class _EmptyScalarResult:
    def all(self) -> list[object]:
        return []


class _CaptureOutboxSession:
    def __init__(self) -> None:
        self.statement = ""

    async def scalars(self, statement: object) -> _EmptyScalarResult:
        self.statement = str(statement)
        return _EmptyScalarResult()


@pytest.mark.asyncio
async def test_dead_letter_sweeper_can_be_limited_to_one_consumer_allowlist() -> None:
    session = _CaptureOutboxSession()
    repository = OutboxRepository(session)  # type: ignore[arg-type]

    count = await repository.dead_letter_exhausted(
        workspace_id=uuid4(),
        now=datetime(2026, 12, 10, 12, tzinfo=UTC),
        max_attempts=8,
        event_types=("paper.trade.closed",),
    )

    assert count == 0
    assert "outbox_event.event_type IN" in session.statement
