"""Unit test cho WP-04F Task 4 (CRY-482): taxonomy approval và lifecycle events."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest

from trading_bot.adapters.database.models import ApprovalRequest, OutboxEvent
from trading_bot.admin.approval_service import ApprovalError, ApprovalService, ApprovalTarget
from trading_bot.application.operational_alert_outbox import (
    HISTORY_ONLY_ALERT_EVENT_TYPES,
    OPERATIONAL_ALERT_EVENT_TYPES,
    TELEGRAM_PUSH_ALERT_EVENT_TYPES,
    OperationalAlertOutboxConsumer,
    format_operational_alert_vi,
    validate_telegram_push_event_types,
)
from trading_bot.auth.policy import Principal, Role
from trading_bot.domain.approvals import ApprovalDecision, ApprovalStatus


class _MemorySession:
    def __init__(self) -> None:
        self.added: list[object] = []

    def add(self, obj: object) -> None:
        self.added.append(obj)

    async def rollback(self) -> None:
        return None


class _MemoryUow:
    def __init__(self, sessions: object, **kwargs: object) -> None:
        del sessions, kwargs
        self.session = _MemorySession()

    async def __aenter__(self) -> _MemoryUow:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None


class _MemoryApprovalRepo:
    def __init__(self, store: dict[UUID, ApprovalRequest], roles_by_mem: dict[UUID, set[Role]]):
        self._store = store
        self._roles_by_mem = roles_by_mem

    async def get_actor_state(self, *, workspace_id: UUID, membership_id: UUID) -> SimpleNamespace:
        del workspace_id
        return SimpleNamespace(
            is_active=True,
            user_id=membership_id,
            membership_id=membership_id,
            roles=frozenset(self._roles_by_mem.get(membership_id, {Role.OWNER})),
        )

    async def find_open_for_scope(self, **kwargs: object) -> ApprovalRequest | None:
        ws = kwargs["workspace_id"]
        action = kwargs["action"]
        st = kwargs["subject_type"]
        sid = kwargs["subject_id"]
        for row in self._store.values():
            if (
                row.workspace_id == ws
                and row.action == action
                and row.subject_type == st
                and row.subject_id == sid
                and row.status in {"PENDING", "APPROVED"}
            ):
                return row
        return None

    async def create(self, **kwargs: object) -> ApprovalRequest:
        row = ApprovalRequest(
            id=uuid4(),
            status=ApprovalStatus.PENDING.value,
            **kwargs,
        )
        self._store[row.id] = row
        return row

    async def get_for_update(
        self, *, workspace_id: UUID, approval_id: UUID
    ) -> ApprovalRequest | None:
        row = self._store.get(approval_id)
        if row is None or row.workspace_id != workspace_id:
            return None
        return row

    async def mark_decision(
        self,
        record: ApprovalRequest,
        *,
        status: ApprovalStatus,
        decided_by: UUID,
        decided_by_user_id: UUID,
        decision_reason: str,
        decided_at: datetime,
    ) -> None:
        record.status = status.value
        record.decided_by = decided_by
        record.decided_by_user_id = decided_by_user_id
        record.decision_reason = decision_reason
        record.decided_at = decided_at

    async def mark_cancelled(self, record: ApprovalRequest, *, reason: str) -> None:
        record.status = ApprovalStatus.CANCELLED.value
        record.decision_reason = reason

    async def mark_expired(self, record: ApprovalRequest, *, reason: str) -> None:
        record.status = ApprovalStatus.EXPIRED.value
        record.decision_reason = reason

    async def mark_stale(self, record: ApprovalRequest, *, reason: str) -> None:
        record.status = ApprovalStatus.STALE.value
        record.decision_reason = reason

    async def mark_consumed(self, record: ApprovalRequest, *, consumed_at: datetime) -> None:
        record.status = ApprovalStatus.CONSUMED.value
        record.consumed_at = consumed_at


def test_approval_taxonomy_push_vs_history_only() -> None:
    expected_push = {
        "approval.requested",
        "approval.approved",
        "approval.rejected",
        "approval.stale",
        "approval.consumed",
    }
    expected_history = {"approval.cancelled", "approval.expired"}
    assert expected_push.issubset(set(TELEGRAM_PUSH_ALERT_EVENT_TYPES))
    assert expected_history == HISTORY_ONLY_ALERT_EVENT_TYPES
    assert (expected_push | expected_history).issubset(set(OPERATIONAL_ALERT_EVENT_TYPES))
    assert not (expected_history & set(TELEGRAM_PUSH_ALERT_EVENT_TYPES))


@pytest.mark.asyncio
async def test_custom_worker_event_list_cannot_enable_history_only() -> None:
    with pytest.raises(ValueError, match="history-only"):
        validate_telegram_push_event_types(["approval.requested", "approval.cancelled"])
    with pytest.raises(ValueError, match="history-only"):
        validate_telegram_push_event_types(["approval.expired"])
    with pytest.raises(ValueError, match="ngoài push allowlist"):
        validate_telegram_push_event_types(["trade.filled"])

    consumer = OperationalAlertOutboxConsumer(
        MagicMock(),
        sender=MagicMock(),
        workspace_id=uuid4(),
    )
    with pytest.raises(ValueError, match="history-only"):
        await consumer.process_owner_deliveries_once(event_types=["approval.cancelled"])


def test_approval_formatter_deep_link_and_redaction() -> None:
    ev = OutboxEvent(
        id=uuid4(),
        workspace_id=uuid4(),
        event_type="approval.requested",
        aggregate_type="approval_request",
        aggregate_id=uuid4(),
        occurred_at=datetime(2026, 12, 2, 2, 0, tzinfo=UTC),
        correlation_id=uuid4(),
        idempotency_key="ops-alert:approval.requested:1",
        schema_version=1,
        payload={
            "mode": "LIVE",
            "reason": "Đề xuất api_key=SECRET_KEY_XYZ",
            "payload_hash": "deadbeef1234",
        },
        status="PENDING",
        attempts=0,
    )
    msg = format_operational_alert_vi(
        ev,
        mode="PAPER",
        workspace_label="WS Live",
        admin_base_url="https://admin.local",
    )
    assert msg.mode == "LIVE"
    assert msg.admin_link == f"https://admin.local/admin/notifications/{ev.id}"
    assert f"Mã sự kiện: {ev.id}" in msg.text_vi
    assert "SECRET_KEY_XYZ" not in msg.text_vi
    assert "deadbeef1234" not in msg.text_vi
    assert "[ĐÃ ẨN BÍ MẬT]" in msg.text_vi


@pytest.mark.asyncio
async def test_approval_lifecycle_transitions_enqueue_exact_sanitized_events() -> None:
    ws_id = uuid4()
    maker_id = uuid4()
    checker_id = uuid4()
    maker = Principal(
        user_id=maker_id,
        membership_id=maker_id,
        workspace_id=ws_id,
        roles=frozenset({Role.OWNER}),
        mfa_verified_at=datetime.now(UTC),
    )
    checker = Principal(
        user_id=checker_id,
        membership_id=checker_id,
        workspace_id=ws_id,
        roles=frozenset({Role.OWNER}),
        mfa_verified_at=datetime.now(UTC),
    )
    now = [datetime(2026, 12, 2, 2, 0, tzinfo=UTC)]
    store: dict[UUID, ApprovalRequest] = {}
    roles = {maker_id: {Role.OWNER}, checker_id: {Role.OWNER}}
    uow_sessions: list[_MemorySession] = []

    def _uow_factory(sessions: object, **kwargs: object) -> _MemoryUow:
        u = _MemoryUow(sessions, **kwargs)
        uow_sessions.append(u.session)
        return u

    svc = ApprovalService(
        sessions=None,
        clock=lambda: now[0],
        unit_of_work_factory=_uow_factory,
        repository_factory=lambda _u: _MemoryApprovalRepo(store, roles),  # type: ignore[arg-type,return-value]
        require_step_up=False,
    )
    # Gắn fake sessions object để _uow() hoạt động
    svc._sessions = object()  # type: ignore[assignment]

    target = ApprovalTarget(
        action="settings.publish",
        subject_type="workspace_settings_version",
        subject_id=uuid4(),
        environment="LIVE",
        expected_revision=1,
        payload={"api_key": "RAW_SECRET", "risk_pct": "0.02"},
    )
    # 1. Create + duplicate create (no-op không enqueue lặp)
    req = await svc.create_request(maker, target, "Bật cấu hình api_key=LEAK_999")
    dup = await svc.create_request(maker, target, "Bật cấu hình api_key=LEAK_999")
    assert dup.id == req.id
    outbox_create = [o for o in uow_sessions[0].added if isinstance(o, OutboxEvent)]
    outbox_dup = [o for o in uow_sessions[1].added if isinstance(o, OutboxEvent)]
    assert len(outbox_create) == 1
    assert outbox_create[0].event_type == "approval.requested"
    assert (
        outbox_create[0].idempotency_key == f"ops-alert:approval.requested:{req.id}:NONE->PENDING"
    )
    assert "payload_hash" not in outbox_create[0].payload
    assert "LEAK_999" not in outbox_create[0].payload["reason"]
    assert "RAW_SECRET" not in str(outbox_create[0].payload)
    assert outbox_dup == []

    # 2. Approve
    await svc.decide_request(checker, req.id, ApprovalDecision.APPROVE, "Đồng ý duyệt")
    outbox_approve = [o for o in uow_sessions[-1].added if isinstance(o, OutboxEvent)]
    assert [o.event_type for o in outbox_approve] == ["approval.approved"]
    assert (
        outbox_approve[0].idempotency_key
        == f"ops-alert:approval.approved:{req.id}:PENDING->APPROVED"
    )

    # 3. Consume trên session (self._sessions = None)
    consume_sess = _MemorySession()
    await svc.consume_request(
        consume_sess,  # type: ignore[arg-type]
        maker,
        req.id,
        "settings.publish",
        ("workspace_settings_version", target.subject_id),
        1,
    )
    outbox_consume = [o for o in consume_sess.added if isinstance(o, OutboxEvent)]
    assert [o.event_type for o in outbox_consume] == ["approval.consumed"]

    # 4. Reject & Cancel & Expire & Stale
    target2 = ApprovalTarget(
        action="settings.publish",
        subject_type="workspace_settings_version",
        subject_id=uuid4(),
        environment="PAPER",
        expected_revision=1,
    )
    req2 = await svc.create_request(maker, target2, "Đề xuất 2")
    await svc.decide_request(checker, req2.id, ApprovalDecision.REJECT, "Từ chối")
    assert [o.event_type for o in uow_sessions[-1].added if isinstance(o, OutboxEvent)] == [
        "approval.rejected"
    ]

    target3 = ApprovalTarget(
        action="settings.publish",
        subject_type="workspace_settings_version",
        subject_id=uuid4(),
        environment="PAPER",
        expected_revision=1,
    )
    req3 = await svc.create_request(maker, target3, "Đề xuất 3")
    await svc.cancel_request(maker, req3.id, "Hủy bỏ")
    assert [o.event_type for o in uow_sessions[-1].added if isinstance(o, OutboxEvent)] == [
        "approval.cancelled"
    ]

    target4 = ApprovalTarget(
        action="settings.publish",
        subject_type="workspace_settings_version",
        subject_id=uuid4(),
        environment="PAPER",
        expected_revision=1,
    )
    req4 = await svc.create_request(maker, target4, "Đề xuất 4")
    now[0] = now[0] + timedelta(hours=25)
    with pytest.raises(ApprovalError) as exc:
        await svc.decide_request(checker, req4.id, ApprovalDecision.APPROVE, "Duyệt muộn")
    assert exc.value.code == "APPROVAL_EXPIRED"
    assert [o.event_type for o in uow_sessions[-1].added if isinstance(o, OutboxEvent)] == [
        "approval.expired"
    ]
