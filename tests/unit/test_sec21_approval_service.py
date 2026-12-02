"""Unit test cho ApprovalService (role, self-approval, step-up, stale, expiry, replay, audit)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from trading_bot.adapters.database.models import ApprovalRequest, AuditEvent
from trading_bot.adapters.database.repositories.approval_requests import ActorMembershipState
from trading_bot.admin.approval_service import (
    ApprovalError,
    ApprovalService,
    ApprovalTarget,
)
from trading_bot.auth.action_challenge import ActionChallengeError, StepUpProof
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.domain.approvals import (
    LEGACY_UNBOUND_HASH,
    ApprovalDecision,
    ApprovalStatus,
    validate_status_transition,
)


@dataclass
class _FakeSession:
    added: list[Any] = field(default_factory=list)
    rollbacks: int = 0
    commits: int = 0
    flushes: int = 0

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        self.flushes += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    async def commit(self) -> None:
        self.commits += 1


class _FakeUnitOfWork:
    def __init__(
        self,
        store: _FakeStore,
        *,
        workspace_id: UUID,
        actor_membership_id: UUID | None = None,
        request_id: UUID | None = None,
    ) -> None:
        self.store = store
        self.workspace_id = workspace_id
        self.actor_membership_id = actor_membership_id
        self.request_id = request_id or uuid4()
        self.session = _FakeSession()
        self.pending_events: list[Any] = []

    def enqueue(self, event: Any) -> None:
        self.pending_events.append(event)

    async def __aenter__(self) -> _FakeUnitOfWork:
        return self

    async def __aexit__(self, exc_type: object, exc: object, traceback: object) -> None:
        if exc_type is None:
            self.store.audit_events.extend(
                obj for obj in self.session.added if isinstance(obj, AuditEvent)
            )
            self.store.outbox_events.extend(self.pending_events)
            await self.session.commit()
        else:
            await self.session.rollback()


@dataclass
class _FakeStore:
    records: dict[UUID, ApprovalRequest] = field(default_factory=dict)
    actors: dict[UUID, ActorMembershipState] = field(default_factory=dict)
    audit_events: list[AuditEvent] = field(default_factory=list)
    outbox_events: list[Any] = field(default_factory=list)


class _FakeRepository:
    def __init__(self, session_or_uow: Any, store: _FakeStore) -> None:
        self._session = getattr(session_or_uow, "session", session_or_uow)
        self._store = store

    async def create(self, **kwargs: Any) -> ApprovalRequest:
        record = ApprovalRequest(
            id=uuid4(),
            created_at=kwargs["created_at"],
            workspace_id=kwargs["workspace_id"],
            bot_id=kwargs["bot_id"],
            trading_account_id=kwargs["trading_account_id"],
            action=kwargs["action"],
            environment=kwargs["environment"],
            subject_type=kwargs["subject_type"],
            subject_id=kwargs["subject_id"],
            subject_version_id=kwargs["subject_version_id"],
            base_version_id=kwargs["base_version_id"],
            expected_revision=kwargs["expected_revision"],
            canonical_payload=kwargs["canonical_payload"],
            payload_hash=kwargs["payload_hash"],
            schema_version=kwargs["schema_version"],
            required_approvals=kwargs["required_approvals"],
            requested_by=kwargs["requested_by"],
            requested_by_user_id=kwargs["requested_by_user_id"],
            decided_by=None,
            decided_by_user_id=None,
            status=ApprovalStatus.PENDING.value,
            reason=kwargs["reason"],
            decision_reason=None,
            decided_at=None,
            expires_at=kwargs["expires_at"],
            consumed_at=None,
        )
        self._store.records[record.id] = record
        return record

    async def get_for_update(
        self, *, workspace_id: UUID, approval_id: UUID
    ) -> ApprovalRequest | None:
        record = self._store.records.get(approval_id)
        if record is None or record.workspace_id != workspace_id:
            return None
        return record

    async def find_open_for_scope(
        self,
        *,
        workspace_id: UUID,
        action: str,
        subject_type: str,
        subject_id: UUID,
        for_update: bool = False,
    ) -> ApprovalRequest | None:
        del for_update
        for record in self._store.records.values():
            if (
                record.workspace_id == workspace_id
                and record.action == action
                and record.subject_type == subject_type
                and record.subject_id == subject_id
                and record.status in {ApprovalStatus.PENDING.value, ApprovalStatus.APPROVED.value}
            ):
                return record
        return None

    async def get_actor_state(
        self, *, workspace_id: UUID, membership_id: UUID
    ) -> ActorMembershipState | None:
        actor = self._store.actors.get(membership_id)
        if actor is None or actor.workspace_id != workspace_id:
            return None
        return actor

    async def mark_decision(
        self,
        record: ApprovalRequest,
        *,
        status: ApprovalStatus,
        decided_by: UUID,
        decided_by_user_id: UUID,
        decision_reason: str,
        decided_at: datetime,
    ) -> ApprovalRequest:
        validate_status_transition(record.status, status)
        record.status = status.value
        record.decided_by = decided_by
        record.decided_by_user_id = decided_by_user_id
        record.decision_reason = decision_reason
        record.decided_at = decided_at
        return record

    async def mark_consumed(
        self, record: ApprovalRequest, *, consumed_at: datetime
    ) -> ApprovalRequest:
        validate_status_transition(record.status, ApprovalStatus.CONSUMED)
        record.status = ApprovalStatus.CONSUMED.value
        record.consumed_at = consumed_at
        return record

    async def mark_stale(
        self, record: ApprovalRequest, *, reason: str | None = None
    ) -> ApprovalRequest:
        validate_status_transition(record.status, ApprovalStatus.STALE)
        record.status = ApprovalStatus.STALE.value
        if reason is not None:
            record.decision_reason = reason
        return record

    async def mark_expired(
        self, record: ApprovalRequest, *, reason: str | None = None
    ) -> ApprovalRequest:
        validate_status_transition(record.status, ApprovalStatus.EXPIRED)
        record.status = ApprovalStatus.EXPIRED.value
        if reason is not None:
            record.decision_reason = reason
        return record

    async def mark_cancelled(
        self, record: ApprovalRequest, *, reason: str | None = None
    ) -> ApprovalRequest:
        validate_status_transition(record.status, ApprovalStatus.CANCELLED)
        record.status = ApprovalStatus.CANCELLED.value
        if reason is not None:
            record.decision_reason = reason
        return record


def _make_principal(
    *,
    workspace_id: UUID,
    user_id: UUID | None = None,
    membership_id: UUID | None = None,
    roles: frozenset[Role],
    now: datetime,
) -> Principal:
    return Principal(
        user_id=user_id or uuid4(),
        membership_id=membership_id or uuid4(),
        workspace_id=workspace_id,
        roles=roles,
        mfa_verified_at=now,
        mfa_method=MfaMethod.TOTP,
        session_id=uuid4(),
    )


def _register_actor(
    store: _FakeStore,
    principal: Principal,
    *,
    membership_status: str = "ACTIVE",
    user_status: str = "ACTIVE",
) -> None:
    store.actors[principal.membership_id] = ActorMembershipState(
        membership_id=principal.membership_id,
        user_id=principal.user_id,
        workspace_id=principal.workspace_id,
        membership_status=membership_status,
        user_status=user_status,
        roles=principal.roles,
    )


def _build_service(
    store: _FakeStore,
    *,
    clock: list[datetime],
    challenge_service: Any = None,
    require_step_up: bool = True,
) -> ApprovalService:
    @asynccontextmanager
    async def _session_cm() -> AsyncIterator[_FakeSession]:
        yield _FakeSession()

    return ApprovalService(
        sessions=lambda: _session_cm(),  # type: ignore[arg-type]
        clock=lambda: clock[0],
        action_challenge_service=challenge_service,
        unit_of_work_factory=lambda sessions, **kw: _FakeUnitOfWork(store, **kw),
        repository_factory=lambda uow_or_session: _FakeRepository(uow_or_session, store),  # type: ignore[arg-type]
        require_step_up=require_step_up,
    )


@pytest.mark.asyncio
async def test_create_decide_consume_happy_path_and_no_secret_in_audit() -> None:
    now = [datetime(2026, 12, 1, 10, 0, tzinfo=UTC)]
    ws = uuid4()
    store = _FakeStore()
    maker = _make_principal(workspace_id=ws, roles=frozenset({Role.STRATEGY_ADMIN}), now=now[0])
    checker = _make_principal(workspace_id=ws, roles=frozenset({Role.OWNER}), now=now[0])
    _register_actor(store, maker)
    _register_actor(store, checker)

    challenge_service = AsyncMock()
    service = _build_service(store, clock=now, challenge_service=challenge_service)

    subject_id = uuid4()
    target = ApprovalTarget(
        action="settings.publish",
        subject_type="workspace_settings_version",
        subject_id=subject_id,
        expected_revision=3,
        payload={"max_leverage": 8, "api_secret": "super-secret-value"},
    )
    created = await service.create_request(maker, target, "Tăng đòn bẩy theo kế hoạch")
    assert created.status == ApprovalStatus.PENDING.value
    assert created.canonical_payload["payload"]["api_secret"] == "[REDACTED]"
    assert [event.event_type for event in store.outbox_events] == ["approval.requested"]

    replayed_request = await service.create_request(maker, target, "Tăng đòn bẩy theo kế hoạch")
    assert replayed_request.id == created.id
    assert [event.event_type for event in store.outbox_events] == ["approval.requested"]

    challenge_id = uuid4()
    approved = await service.decide_request(
        checker,
        created.id,
        ApprovalDecision.APPROVE,
        "Đã rà soát rủi ro",
        challenge_id=challenge_id,
    )
    assert approved.status == ApprovalStatus.APPROVED.value
    assert approved.decided_by == checker.membership_id
    challenge_service.consume_proof.assert_awaited_once()
    assert [event.event_type for event in store.outbox_events] == [
        "approval.requested",
        "approval.approved",
    ]

    tx_session = _FakeSession()
    consumed = await service.consume_request(
        tx_session,  # type: ignore[arg-type]
        maker,
        created.id,
        "settings.publish",
        target,
        3,
    )
    assert consumed.status == ApprovalStatus.CONSUMED.value
    assert consumed.consumed_at == now[0]
    consume_notifications = [obj for obj in tx_session.added if getattr(obj, "event_type", None)]
    assert [event.event_type for event in consume_notifications] == ["approval.consumed"]
    assert consume_notifications[0].payload["approval_id"] == str(created.id)
    assert "payload_hash" not in consume_notifications[0].payload
    assert "diff" not in consume_notifications[0].payload

    # Không có secret thô nào lọt vào audit log
    consume_audits = [obj for obj in tx_session.added if isinstance(obj, AuditEvent)]
    assert len(store.audit_events) == 2
    assert len(consume_audits) == 1
    assert consume_audits[0].action == "approval.consumed"
    for event in [*store.audit_events, *consume_audits]:
        assert "super-secret-value" not in (event.reason or "")
        assert "super-secret-value" not in (event.after_hash or "")

    # Replay consume bị chặn
    with pytest.raises(ApprovalError) as replay_err:
        await service.consume_request(
            tx_session,  # type: ignore[arg-type]
            maker,
            created.id,
            "settings.publish",
            target,
            3,
        )
    assert replay_err.value.status_code == 409
    assert replay_err.value.code == "APPROVAL_ALREADY_CONSUMED"


@pytest.mark.asyncio
async def test_self_approval_blocked_for_same_membership_and_same_user() -> None:
    now = [datetime(2026, 12, 1, 10, 0, tzinfo=UTC)]
    ws = uuid4()
    shared_user = uuid4()
    store = _FakeStore()
    maker = _make_principal(
        workspace_id=ws, user_id=shared_user, roles=frozenset({Role.OWNER}), now=now[0]
    )
    alias_membership = _make_principal(
        workspace_id=ws, user_id=shared_user, roles=frozenset({Role.OWNER}), now=now[0]
    )
    _register_actor(store, maker)
    _register_actor(store, alias_membership)

    service = _build_service(store, clock=now, require_step_up=False)
    target = ApprovalTarget(
        action="settings.publish",
        subject_type="workspace_settings_version",
        subject_id=uuid4(),
        expected_revision=1,
        payload={"max_leverage": 10},
    )
    created = await service.create_request(maker, target, "Đề xuất")

    with pytest.raises(ApprovalError) as same_member_err:
        await service.decide_request(maker, created.id, ApprovalDecision.APPROVE, "Tự duyệt")
    assert same_member_err.value.status_code == 403

    with pytest.raises(ApprovalError) as same_user_err:
        await service.decide_request(
            alias_membership, created.id, ApprovalDecision.APPROVE, "Tự duyệt qua membership khác"
        )
    assert same_user_err.value.status_code == 403


@pytest.mark.asyncio
async def test_role_matrix_and_inactive_actor_rejected() -> None:
    now = [datetime(2026, 12, 1, 10, 0, tzinfo=UTC)]
    ws = uuid4()
    store = _FakeStore()
    maker = _make_principal(workspace_id=ws, roles=frozenset({Role.STRATEGY_ADMIN}), now=now[0])
    operator = _make_principal(workspace_id=ws, roles=frozenset({Role.OPERATOR}), now=now[0])
    revoked_owner = _make_principal(workspace_id=ws, roles=frozenset({Role.OWNER}), now=now[0])
    _register_actor(store, maker)
    _register_actor(store, operator)
    _register_actor(store, revoked_owner, membership_status="REVOKED")

    service = _build_service(store, clock=now, require_step_up=False)
    created = await service.create_request(
        maker,
        ApprovalTarget(
            action="settings.publish",
            subject_type="workspace_settings_version",
            subject_id=uuid4(),
            expected_revision=2,
        ),
        "Đề xuất",
    )

    with pytest.raises(ApprovalError) as op_err:
        await service.decide_request(operator, created.id, ApprovalDecision.APPROVE, "Duyệt thử")
    assert op_err.value.status_code == 403
    assert op_err.value.code == "APPROVAL_FORBIDDEN"

    with pytest.raises(ApprovalError) as rev_err:
        await service.decide_request(
            revoked_owner, created.id, ApprovalDecision.APPROVE, "Duyệt khi bị thu hồi"
        )
    assert rev_err.value.status_code == 403
    assert rev_err.value.code == "APPROVAL_ACTOR_INACTIVE"


@pytest.mark.asyncio
async def test_step_up_required_and_failure_propagated() -> None:
    now = [datetime(2026, 12, 1, 10, 0, tzinfo=UTC)]
    ws = uuid4()
    store = _FakeStore()
    maker = _make_principal(workspace_id=ws, roles=frozenset({Role.STRATEGY_ADMIN}), now=now[0])
    checker = _make_principal(workspace_id=ws, roles=frozenset({Role.OWNER}), now=now[0])
    _register_actor(store, maker)
    _register_actor(store, checker)

    challenge_service = AsyncMock()
    challenge_service.consume_proof.side_effect = ActionChallengeError(
        403, "STEP_UP_CODE_INVALID", "Mã TOTP không đúng"
    )
    service = _build_service(store, clock=now, challenge_service=challenge_service)
    created = await service.create_request(
        maker,
        ApprovalTarget(
            action="settings.publish",
            subject_type="workspace_settings_version",
            subject_id=uuid4(),
            expected_revision=1,
        ),
        "Đề xuất",
    )

    with pytest.raises(ApprovalError) as missing_step_up:
        await service.decide_request(checker, created.id, ApprovalDecision.APPROVE, "Thiếu TOTP")
    assert missing_step_up.value.status_code == 403
    assert missing_step_up.value.code == "STEP_UP_REQUIRED"

    with pytest.raises(ActionChallengeError):
        await service.decide_request(
            checker,
            created.id,
            ApprovalDecision.APPROVE,
            "Sai TOTP",
            step_up=StepUpProof(challenge_id=uuid4(), code="000000"),
        )


@pytest.mark.asyncio
async def test_expiry_stale_replay_and_legacy_unbound_rejected() -> None:
    now = [datetime(2026, 12, 1, 10, 0, tzinfo=UTC)]
    ws = uuid4()
    store = _FakeStore()
    maker = _make_principal(workspace_id=ws, roles=frozenset({Role.STRATEGY_ADMIN}), now=now[0])
    checker = _make_principal(workspace_id=ws, roles=frozenset({Role.OWNER}), now=now[0])
    _register_actor(store, maker)
    _register_actor(store, checker)

    service = _build_service(store, clock=now, require_step_up=False)
    target = ApprovalTarget(
        action="settings.publish",
        subject_type="workspace_settings_version",
        subject_id=uuid4(),
        expected_revision=4,
        payload={"max_leverage": 5},
    )
    created = await service.create_request(maker, target, "Đề xuất")
    await service.decide_request(checker, created.id, ApprovalDecision.APPROVE, "Duyệt")

    # 1. Stale revision mismatch -> ghi STALE bền vững trước 409
    tx1 = _FakeSession()
    with pytest.raises(ApprovalError) as stale_err:
        await service.consume_request(
            tx1,  # type: ignore[arg-type]
            maker,
            created.id,
            "settings.publish",
            target,
            expected_revision=999,
        )
    assert stale_err.value.status_code == 409
    assert stale_err.value.code == "APPROVAL_STALE"
    assert store.records[created.id].status == ApprovalStatus.STALE.value
    assert [event.event_type for event in store.outbox_events][-1] == "approval.stale"

    # 2. Expiry khi quá 5 phút với runtime action -> ghi EXPIRED trước 409
    runtime_target = ApprovalTarget(
        action="workspace.runtime.release",
        subject_type="workspace",
        subject_id=ws,
        expected_revision=1,
    )
    rt_req = await service.create_request(maker, runtime_target, "Mở khóa runtime")
    now[0] = now[0] + timedelta(minutes=6)
    with pytest.raises(ApprovalError) as exp_err:
        await service.decide_request(checker, rt_req.id, ApprovalDecision.APPROVE, "Quá hạn")
    assert exp_err.value.status_code == 409
    assert exp_err.value.code == "APPROVAL_EXPIRED"
    assert store.records[rt_req.id].status == ApprovalStatus.EXPIRED.value
    assert [event.event_type for event in store.outbox_events][-1] == "approval.expired"

    # 3. Legacy unbound -> bị từ chối 409
    legacy_id = uuid4()
    store.records[legacy_id] = ApprovalRequest(
        id=legacy_id,
        created_at=now[0],
        workspace_id=ws,
        bot_id=None,
        trading_account_id=None,
        action="settings.publish",
        environment="PAPER",
        subject_type="workspace_settings_version",
        subject_id=uuid4(),
        subject_version_id=None,
        base_version_id=None,
        expected_revision=None,
        canonical_payload={},
        payload_hash=LEGACY_UNBOUND_HASH,
        schema_version=1,
        required_approvals=1,
        requested_by=maker.membership_id,
        requested_by_user_id=maker.user_id,
        decided_by=checker.membership_id,
        decided_by_user_id=checker.user_id,
        status=ApprovalStatus.APPROVED.value,
        reason="legacy",
        decision_reason=None,
        decided_at=now[0],
        expires_at=now[0] + timedelta(hours=1),
        consumed_at=None,
    )
    with pytest.raises(ApprovalError) as leg_err:
        await service.consume_request(
            _FakeSession(),  # type: ignore[arg-type]
            maker,
            legacy_id,
            "settings.publish",
            store.records[legacy_id].subject_id,
            None,
        )
    assert leg_err.value.status_code == 409
    assert leg_err.value.code == "APPROVAL_LEGACY_UNBOUND"


@pytest.mark.asyncio
async def test_rejected_and_cancelled_requests_emit_single_transition_events() -> None:
    now = [datetime(2026, 12, 1, 10, 0, tzinfo=UTC)]
    ws = uuid4()
    store = _FakeStore()
    maker = _make_principal(workspace_id=ws, roles=frozenset({Role.STRATEGY_ADMIN}), now=now[0])
    checker = _make_principal(workspace_id=ws, roles=frozenset({Role.OWNER}), now=now[0])
    _register_actor(store, maker)
    _register_actor(store, checker)
    service = _build_service(store, clock=now, require_step_up=False)

    rejected = await service.create_request(
        maker,
        ApprovalTarget(
            action="settings.publish",
            subject_type="workspace_settings_version",
            subject_id=uuid4(),
            expected_revision=1,
        ),
        "Đề xuất cần xem xét",
    )
    await service.decide_request(checker, rejected.id, ApprovalDecision.REJECT, "Không chấp thuận")

    cancelled = await service.create_request(
        maker,
        ApprovalTarget(
            action="settings.publish",
            subject_type="workspace_settings_version",
            subject_id=uuid4(),
            expected_revision=2,
        ),
        "Đề xuất khác",
    )
    await service.cancel_request(maker, cancelled.id, "Người đề xuất đã rút lại")

    assert [event.event_type for event in store.outbox_events] == [
        "approval.requested",
        "approval.rejected",
        "approval.requested",
        "approval.cancelled",
    ]
