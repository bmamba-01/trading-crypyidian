"""Service approval dùng chung, state machine và kiểm soát maker-checker (SEC-21).

Mọi thao tác tạo, phê duyệt/từ chối, hủy và tiêu thụ một lần (`consume_request`) đều:
- kiểm tra allowlist action & capability từ DB hiện hành (`ACTIVE` membership & user);
- cấm tự phê duyệt ở cả `membership_id` lẫn `user_id`;
- yêu cầu step-up SEC-20 khi `decide_request`;
- khóa hàng `FOR UPDATE` để chống replay/concurrent consume;
- ghi bền vững trạng thái `STALE` / `EXPIRED` trước khi ném lỗi 409;
- ghi `AuditEvent` append-only và không lộ bí mật.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from trading_bot.adapters.database.models import ApprovalRequest, AuditEvent
from trading_bot.adapters.database.repositories.approval_requests import (
    ActorMembershipState,
    ApprovalRequestRepository,
)
from trading_bot.application.operational_alert_outbox import enqueue_approval_notification
from trading_bot.application.outbox import UnitOfWork
from trading_bot.auth.action_challenge import ActionChallengeService, StepUpProof
from trading_bot.auth.policy import ROLE_PERMISSIONS, Permission, Principal, Role
from trading_bot.domain.approvals import (
    LEGACY_UNBOUND_HASH,
    ApprovalDecision,
    ApprovalPolicy,
    ApprovalStatus,
    canonical_approval_payload,
    hash_approval_payload,
    redact_sensitive_fields,
)
from trading_bot.domain.events import state_hash
from trading_bot.observability.security_audit import sanitize_audit_reason


class ApprovalError(Exception):
    """Lỗi nghiệp vụ/bảo mật trong vòng đời approval SEC-21."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        super().__init__(message)

    def as_detail(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


@dataclass(frozen=True, slots=True)
class ApprovalTarget:
    """Thông tin đối tượng gắn chặt với một approval request."""

    action: str
    subject_type: str
    subject_id: UUID
    environment: str = "PAPER"
    subject_version_id: UUID | None = None
    base_version_id: UUID | None = None
    expected_revision: int | None = None
    bot_id: UUID | None = None
    trading_account_id: UUID | None = None
    payload: Mapping[str, Any] | BaseModel | None = None


@dataclass(frozen=True, slots=True)
class ApprovalRequestSnapshot:
    """Ảnh chụp bất biến của `ApprovalRequest` trả về cho caller/API."""

    id: UUID
    workspace_id: UUID
    action: str
    environment: str
    subject_type: str
    subject_id: UUID
    subject_version_id: UUID | None
    base_version_id: UUID | None
    expected_revision: int | None
    canonical_payload: dict[str, Any]
    payload_hash: str
    schema_version: int
    required_approvals: int
    requested_by: UUID
    requested_by_user_id: UUID | None
    decided_by: UUID | None
    decided_by_user_id: UUID | None
    status: str
    reason: str | None
    decision_reason: str | None
    created_at: datetime
    decided_at: datetime | None
    expires_at: datetime | None
    consumed_at: datetime | None


def _to_snapshot(record: ApprovalRequest) -> ApprovalRequestSnapshot:
    return ApprovalRequestSnapshot(
        id=record.id,
        workspace_id=record.workspace_id,
        action=record.action,
        environment=record.environment,
        subject_type=record.subject_type,
        subject_id=record.subject_id,
        subject_version_id=record.subject_version_id,
        base_version_id=record.base_version_id,
        expected_revision=record.expected_revision,
        canonical_payload=dict(record.canonical_payload or {}),
        payload_hash=record.payload_hash,
        schema_version=record.schema_version,
        required_approvals=record.required_approvals,
        requested_by=record.requested_by,
        requested_by_user_id=record.requested_by_user_id,
        decided_by=record.decided_by,
        decided_by_user_id=record.decided_by_user_id,
        status=record.status,
        reason=record.reason,
        decision_reason=record.decision_reason,
        created_at=record.created_at,
        decided_at=record.decided_at,
        expires_at=record.expires_at,
        consumed_at=record.consumed_at,
    )


def _require_aware(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("Thời điểm approval phải có timezone (UTC).")
    return dt.astimezone(UTC)


def _has_permission(roles: frozenset[Role], capability: str) -> bool:
    try:
        required = Permission(capability)
    except ValueError:
        return False
    return any(required in ROLE_PERMISSIONS.get(role, frozenset()) for role in roles)


def _build_canonical_payload(target: ApprovalTarget) -> tuple[dict[str, Any], str]:
    raw_payload: dict[str, Any]
    if target.payload is None:
        raw_payload = {}
    elif isinstance(target.payload, BaseModel):
        raw_payload = target.payload.model_dump(mode="json")
    else:
        raw_payload = dict(target.payload)

    redacted = redact_sensitive_fields(raw_payload)
    canonical_envelope: dict[str, Any] = {
        "action": target.action,
        "environment": target.environment.strip().upper(),
        "subject_type": target.subject_type.strip(),
        "subject_id": str(target.subject_id),
        "subject_version_id": str(target.subject_version_id)
        if target.subject_version_id is not None
        else None,
        "base_version_id": str(target.base_version_id)
        if target.base_version_id is not None
        else None,
        "expected_revision": target.expected_revision,
        "payload": redacted,
    }
    # Đảm bảo tính JSON deterministic trước khi lưu và băm SHA-256.
    canonical_json = canonical_approval_payload(canonical_envelope)
    import json

    stored_dict = json.loads(canonical_json)
    return stored_dict, hash_approval_payload(canonical_envelope)


def _record_audit_on_session(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    actor_membership_id: UUID,
    action: str,
    target_id: UUID,
    reason: str,
    before_state: dict[str, Any] | None,
    after_state: dict[str, Any] | None,
    created_at: datetime,
    request_id: UUID | None = None,
) -> None:
    session.add(
        AuditEvent(
            id=uuid4(),
            occurred_at=created_at,
            workspace_id=workspace_id,
            actor_membership_id=actor_membership_id,
            action=action,
            target_type="approval_request",
            target_id=target_id,
            reason=sanitize_audit_reason(reason),
            before_hash=state_hash(before_state) if before_state is not None else None,
            after_hash=state_hash(after_state) if after_state is not None else None,
            request_id=request_id or uuid4(),
        )
    )


def _enqueue_approval_transition(
    event_sink: Any,
    *,
    record: ApprovalRequest,
    event_type: str,
    previous_status: str | None,
    status: ApprovalStatus,
    reason: str,
    occurred_at: datetime,
    correlation_id: UUID | None = None,
) -> None:
    """Ghi metadata tối thiểu của transition cùng transaction hiện hành."""
    enqueue_approval_notification(
        event_sink,
        workspace_id=record.workspace_id,
        event_type=event_type,
        approval_id=record.id,
        action=record.action,
        environment=record.environment,
        subject_type=record.subject_type,
        subject_id=record.subject_id,
        previous_status=previous_status,
        status=status.value,
        occurred_at=occurred_at,
        correlation_id=correlation_id or uuid4(),
        reason=reason,
    )


class ApprovalService:
    """Điều phối vòng đời request approval độc lập theo SEC-21."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession] | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
        action_challenge_service: ActionChallengeService | None = None,
        unit_of_work_factory: Callable[..., Any] = UnitOfWork,
        repository_factory: Callable[[Any], ApprovalRequestRepository] = (
            ApprovalRequestRepository
        ),
        require_step_up: bool = True,
    ) -> None:
        self._sessions = sessions
        self._clock = clock or (lambda: datetime.now(UTC))
        self._action_challenge_service = action_challenge_service
        self._unit_of_work_factory = unit_of_work_factory
        self._repository_factory = repository_factory
        self._require_step_up = require_step_up

    def _uow(self, principal: Principal, *, request_id: UUID | None = None) -> Any:
        if self._sessions is None:
            raise RuntimeError("ApprovalService cần session factory để mở transaction.")
        return self._unit_of_work_factory(
            self._sessions,
            workspace_id=principal.workspace_id,
            actor_membership_id=principal.membership_id,
            request_id=request_id,
        )

    async def _require_active_actor(
        self, repo: ApprovalRequestRepository, principal: Principal
    ) -> ActorMembershipState:
        state = await repo.get_actor_state(
            workspace_id=principal.workspace_id,
            membership_id=principal.membership_id,
        )
        if state is None or not state.is_active:
            raise ApprovalError(
                403,
                "APPROVAL_ACTOR_INACTIVE",
                "Tài khoản hoặc tư cách thành viên không còn trạng thái ACTIVE.",
            )
        if state.user_id != principal.user_id:
            raise ApprovalError(
                403,
                "APPROVAL_ACTOR_MISMATCH",
                "Định danh người dùng không khớp hồ sơ thành viên.",
            )
        if not state.roles:
            raise ApprovalError(
                403,
                "APPROVAL_FORBIDDEN",
                "Thành viên chưa được gán vai trò hợp lệ trong workspace.",
            )
        return state

    async def _persist_terminal_before_409(
        self,
        *,
        session: AsyncSession,
        principal: Principal,
        record: ApprovalRequest,
        target_status: ApprovalStatus,
        reason: str,
        now: datetime,
        audit_action: str,
    ) -> None:
        """Lưu bền vững trạng thái terminal (`STALE`/`EXPIRED`) trước khi ném 409."""
        if self._sessions is None:
            repo = self._repository_factory(session)
            prev_status = record.status
            if target_status is ApprovalStatus.EXPIRED:
                await repo.mark_expired(record, reason=reason)
            else:
                await repo.mark_stale(record, reason=reason)
            _record_audit_on_session(
                session,
                workspace_id=principal.workspace_id,
                actor_membership_id=principal.membership_id,
                action=audit_action,
                target_id=record.id,
                reason=reason,
                before_state={"status": record.status},
                after_state={"status": target_status.value},
                created_at=now,
            )
            _enqueue_approval_transition(
                session,
                record=record,
                event_type=(
                    "approval.expired"
                    if target_status is ApprovalStatus.EXPIRED
                    else "approval.stale"
                ),
                previous_status=prev_status,
                status=target_status,
                reason=reason,
                occurred_at=now,
            )
            return

        # Lấy ID trước khi rollback vì rollback sẽ expire các thuộc tính ORM trên record.
        approval_id = record.id
        # Giải phóng lock trên transaction hiện hành trước khi mở transaction ghi bền vững.
        await session.rollback()
        async with self._uow(principal) as unit:
            repo = self._repository_factory(unit)
            locked = await repo.get_for_update(
                workspace_id=principal.workspace_id, approval_id=approval_id
            )
            if locked is not None and locked.status in {
                ApprovalStatus.PENDING.value,
                ApprovalStatus.APPROVED.value,
            }:
                prev_status = locked.status
                if target_status is ApprovalStatus.EXPIRED:
                    await repo.mark_expired(locked, reason=reason)
                else:
                    await repo.mark_stale(locked, reason=reason)
                _record_audit_on_session(
                    unit.session,
                    workspace_id=principal.workspace_id,
                    actor_membership_id=principal.membership_id,
                    action=audit_action,
                    target_id=locked.id,
                    reason=reason,
                    before_state={"status": prev_status},
                    after_state={"status": target_status.value},
                    created_at=now,
                )
                _enqueue_approval_transition(
                    unit,
                    record=locked,
                    event_type=(
                        "approval.expired"
                        if target_status is ApprovalStatus.EXPIRED
                        else "approval.stale"
                    ),
                    previous_status=prev_status,
                    status=target_status,
                    reason=reason,
                    occurred_at=now,
                )

    async def create_request(
        self,
        actor: Principal,
        target: ApprovalTarget,
        reason: str,
        *,
        request_id: UUID | None = None,
    ) -> ApprovalRequestSnapshot:
        """Tạo yêu cầu phê duyệt mới gắn chặt scope, revision và payload hash."""
        clean_reason = reason.strip()
        if not clean_reason:
            raise ApprovalError(422, "APPROVAL_REASON_REQUIRED", "Cần nêu lý do đề xuất.")
        if not ApprovalPolicy.is_allowed_action(target.action):
            raise ApprovalError(
                422,
                "APPROVAL_ACTION_UNSUPPORTED",
                f"Hành động không nằm trong allowlist approval: {target.action}",
            )
        clean_subject_type = target.subject_type.strip()
        if not clean_subject_type:
            raise ApprovalError(
                422, "APPROVAL_SUBJECT_REQUIRED", "Thiếu loại đối tượng (`subject_type`)."
            )
        if (target.bot_id is None) != (target.trading_account_id is None):
            raise ApprovalError(
                422,
                "APPROVAL_BOT_SCOPE_INVALID",
                "Phạm vi bot phải cung cấp đủ cả `bot_id` và `trading_account_id`.",
            )

        clean_env = target.environment.strip().upper() or "PAPER"
        stored_payload, payload_hash = _build_canonical_payload(target)
        now = _require_aware(self._clock())
        expires_at = now + ApprovalPolicy.expiry_ttl(target.action, clean_env)

        async with self._uow(actor, request_id=request_id) as unit:
            repo = self._repository_factory(unit)
            actor_state = await self._require_active_actor(repo, actor)
            existing = await repo.find_open_for_scope(
                workspace_id=actor.workspace_id,
                action=target.action,
                subject_type=clean_subject_type,
                subject_id=target.subject_id,
                for_update=True,
            )
            if existing is not None:
                if (
                    existing.payload_hash == payload_hash
                    and existing.expected_revision == target.expected_revision
                    and (existing.expires_at is None or existing.expires_at > now)
                ):
                    return _to_snapshot(existing)
                raise ApprovalError(
                    409,
                    "APPROVAL_ALREADY_OPEN",
                    "Đã tồn tại yêu cầu phê duyệt đang mở cho đối tượng này.",
                )

            record = await repo.create(
                workspace_id=actor.workspace_id,
                bot_id=target.bot_id,
                trading_account_id=target.trading_account_id,
                action=target.action,
                environment=clean_env,
                subject_type=clean_subject_type,
                subject_id=target.subject_id,
                subject_version_id=target.subject_version_id,
                base_version_id=target.base_version_id,
                expected_revision=target.expected_revision,
                canonical_payload=stored_payload,
                payload_hash=payload_hash,
                requested_by=actor_state.membership_id,
                requested_by_user_id=actor_state.user_id,
                reason=clean_reason,
                created_at=now,
                expires_at=expires_at,
                schema_version=1,
                required_approvals=1,
            )
            _record_audit_on_session(
                unit.session,
                workspace_id=actor.workspace_id,
                actor_membership_id=actor_state.membership_id,
                action="approval.created",
                target_id=record.id,
                reason=clean_reason,
                before_state=None,
                after_state={
                    "action": record.action,
                    "environment": record.environment,
                    "subject_type": record.subject_type,
                    "subject_id": str(record.subject_id),
                    "payload_hash": record.payload_hash,
                    "status": record.status,
                },
                created_at=now,
                request_id=request_id,
            )
            _enqueue_approval_transition(
                unit,
                record=record,
                event_type="approval.requested",
                previous_status=None,
                status=ApprovalStatus.PENDING,
                reason=clean_reason,
                occurred_at=now,
                correlation_id=request_id,
            )
            return _to_snapshot(record)

    async def decide_request(
        self,
        actor: Principal,
        approval_id: UUID,
        decision: ApprovalDecision | str,
        reason: str,
        challenge_id: UUID | None = None,
        *,
        step_up: StepUpProof | None = None,
        request_id: UUID | None = None,
    ) -> ApprovalRequestSnapshot:
        """Phê duyệt hoặc từ chối request PENDING; chặn tự duyệt và bắt buộc SEC-20."""
        clean_reason = reason.strip()
        if not clean_reason:
            raise ApprovalError(422, "APPROVAL_REASON_REQUIRED", "Cần nêu lý do quyết định.")
        try:
            parsed_decision = ApprovalDecision(str(decision).strip().upper())
        except ValueError as error:
            raise ApprovalError(
                422, "APPROVAL_DECISION_INVALID", "Quyết định chỉ chấp nhận APPROVE hoặc REJECT."
            ) from error

        now = _require_aware(self._clock())
        deferred_error: ApprovalError | None = None
        snapshot: ApprovalRequestSnapshot | None = None
        step_up_payload: dict[str, Any] | None = None
        step_up_action: str | None = None

        async with self._uow(actor, request_id=request_id) as unit:
            repo = self._repository_factory(unit)
            actor_state = await self._require_active_actor(repo, actor)
            record = await repo.get_for_update(
                workspace_id=actor.workspace_id, approval_id=approval_id
            )
            if record is None:
                raise ApprovalError(404, "APPROVAL_NOT_FOUND", "Không tìm thấy yêu cầu phê duyệt.")

            if record.payload_hash == LEGACY_UNBOUND_HASH or record.schema_version < 1:
                if record.status == ApprovalStatus.PENDING.value:
                    previous_status = record.status
                    stale_reason = "Yêu cầu legacy thiếu ràng buộc SEC-21."
                    await repo.mark_stale(record, reason="Yêu cầu legacy thiếu ràng buộc SEC-21.")
                    _record_audit_on_session(
                        unit.session,
                        workspace_id=actor.workspace_id,
                        actor_membership_id=actor_state.membership_id,
                        action="approval.stale",
                        target_id=record.id,
                        reason=stale_reason,
                        before_state={"status": previous_status},
                        after_state={"status": ApprovalStatus.STALE.value},
                        created_at=now,
                        request_id=request_id,
                    )
                    _enqueue_approval_transition(
                        unit,
                        record=record,
                        event_type="approval.stale",
                        previous_status=previous_status,
                        status=ApprovalStatus.STALE,
                        reason=stale_reason,
                        occurred_at=now,
                        correlation_id=request_id,
                    )
                deferred_error = ApprovalError(
                    409,
                    "APPROVAL_LEGACY_UNBOUND",
                    "Yêu cầu phê duyệt legacy không đủ điều kiện bảo mật SEC-21.",
                )
            elif record.status != ApprovalStatus.PENDING.value:
                raise ApprovalError(
                    409,
                    "APPROVAL_INVALID_STATE",
                    f"Yêu cầu đang ở trạng thái {record.status}, không thể quyết định.",
                )
            elif record.expires_at is not None and record.expires_at <= now:
                await repo.mark_expired(record, reason="Yêu cầu đã hết hạn phê duyệt.")
                _record_audit_on_session(
                    unit.session,
                    workspace_id=actor.workspace_id,
                    actor_membership_id=actor_state.membership_id,
                    action="approval.expired",
                    target_id=record.id,
                    reason="Yêu cầu đã hết hạn phê duyệt.",
                    before_state={"status": ApprovalStatus.PENDING.value},
                    after_state={"status": ApprovalStatus.EXPIRED.value},
                    created_at=now,
                    request_id=request_id,
                )
                _enqueue_approval_transition(
                    unit,
                    record=record,
                    event_type="approval.expired",
                    previous_status=ApprovalStatus.PENDING.value,
                    status=ApprovalStatus.EXPIRED,
                    reason="Yêu cầu đã hết hạn phê duyệt.",
                    occurred_at=now,
                    correlation_id=request_id,
                )
                deferred_error = ApprovalError(
                    409, "APPROVAL_EXPIRED", "Yêu cầu phê duyệt đã hết hạn."
                )
            else:
                if not ApprovalPolicy.is_allowed_action(record.action):
                    raise ApprovalError(
                        422,
                        "APPROVAL_ACTION_UNSUPPORTED",
                        f"Hành động không nằm trong allowlist: {record.action}",
                    )
                capability = ApprovalPolicy.checker_capability(record.action)
                if not _has_permission(actor_state.roles, capability):
                    raise ApprovalError(
                        403,
                        "APPROVAL_FORBIDDEN",
                        "Bạn không có quyền phê duyệt loại yêu cầu này.",
                    )
                if actor_state.membership_id == record.requested_by or (
                    record.requested_by_user_id is not None
                    and actor_state.user_id == record.requested_by_user_id
                ):
                    raise ApprovalError(
                        403,
                        "APPROVAL_SELF_APPROVAL_FORBIDDEN",
                        "Người duyệt phải là tài khoản khác người lập đề xuất (maker-checker).",
                    )

                proof = step_up
                if proof is None and challenge_id is not None:
                    proof = StepUpProof(challenge_id=challenge_id)
                if self._require_step_up:
                    if proof is None:
                        raise ApprovalError(
                            403,
                            "STEP_UP_REQUIRED",
                            "Quyết định approval yêu cầu xác thực step-up SEC-20.",
                        )
                    step_up_action = record.action
                    step_up_payload = {
                        "approval_id": str(record.id),
                        "decision": parsed_decision.value,
                        "payload_hash": record.payload_hash,
                    }
                    if self._action_challenge_service is not None:
                        await self._action_challenge_service.consume_proof(
                            actor,
                            proof=proof,
                            action=step_up_action,
                            payload=step_up_payload,
                        )

                next_status = (
                    ApprovalStatus.APPROVED
                    if parsed_decision is ApprovalDecision.APPROVE
                    else ApprovalStatus.REJECTED
                )
                await repo.mark_decision(
                    record,
                    status=next_status,
                    decided_by=actor_state.membership_id,
                    decided_by_user_id=actor_state.user_id,
                    decision_reason=clean_reason,
                    decided_at=now,
                )
                _record_audit_on_session(
                    unit.session,
                    workspace_id=actor.workspace_id,
                    actor_membership_id=actor_state.membership_id,
                    action=(
                        "approval.approved"
                        if next_status is ApprovalStatus.APPROVED
                        else "approval.rejected"
                    ),
                    target_id=record.id,
                    reason=clean_reason,
                    before_state={"status": ApprovalStatus.PENDING.value},
                    after_state={
                        "status": next_status.value,
                        "decided_by": str(actor_state.membership_id),
                        "payload_hash": record.payload_hash,
                    },
                    created_at=now,
                    request_id=request_id,
                )
                _enqueue_approval_transition(
                    unit,
                    record=record,
                    event_type=(
                        "approval.approved"
                        if next_status is ApprovalStatus.APPROVED
                        else "approval.rejected"
                    ),
                    previous_status=ApprovalStatus.PENDING.value,
                    status=next_status,
                    reason=clean_reason,
                    occurred_at=now,
                    correlation_id=request_id,
                )
                snapshot = _to_snapshot(record)

        if deferred_error is not None:
            raise deferred_error
        assert snapshot is not None
        return snapshot

    async def cancel_request(
        self,
        actor: Principal,
        approval_id: UUID,
        reason: str,
        *,
        request_id: UUID | None = None,
    ) -> ApprovalRequestSnapshot:
        """Cho phép maker (hoặc OWNER) hủy yêu cầu đang PENDING hoặc APPROVED."""
        clean_reason = reason.strip()
        if not clean_reason:
            raise ApprovalError(422, "APPROVAL_REASON_REQUIRED", "Cần nêu lý do hủy yêu cầu.")
        now = _require_aware(self._clock())

        async with self._uow(actor, request_id=request_id) as unit:
            repo = self._repository_factory(unit)
            actor_state = await self._require_active_actor(repo, actor)
            record = await repo.get_for_update(
                workspace_id=actor.workspace_id, approval_id=approval_id
            )
            if record is None:
                raise ApprovalError(404, "APPROVAL_NOT_FOUND", "Không tìm thấy yêu cầu phê duyệt.")

            is_maker = actor_state.membership_id == record.requested_by or (
                record.requested_by_user_id is not None
                and actor_state.user_id == record.requested_by_user_id
            )
            if not is_maker and Role.OWNER not in actor_state.roles:
                raise ApprovalError(
                    403,
                    "APPROVAL_FORBIDDEN",
                    "Chỉ người đề xuất hoặc OWNER mới có quyền hủy yêu cầu này.",
                )
            if record.status not in {
                ApprovalStatus.PENDING.value,
                ApprovalStatus.APPROVED.value,
            }:
                raise ApprovalError(
                    409,
                    "APPROVAL_INVALID_STATE",
                    f"Không thể hủy yêu cầu đang ở trạng thái {record.status}.",
                )
            prev_status = record.status
            await repo.mark_cancelled(record, reason=clean_reason)
            _record_audit_on_session(
                unit.session,
                workspace_id=actor.workspace_id,
                actor_membership_id=actor_state.membership_id,
                action="approval.cancelled",
                target_id=record.id,
                reason=clean_reason,
                before_state={"status": prev_status},
                after_state={"status": ApprovalStatus.CANCELLED.value},
                created_at=now,
                request_id=request_id,
            )
            _enqueue_approval_transition(
                unit,
                record=record,
                event_type="approval.cancelled",
                previous_status=prev_status,
                status=ApprovalStatus.CANCELLED,
                reason=clean_reason,
                occurred_at=now,
                correlation_id=request_id,
            )
            return _to_snapshot(record)

    async def consume_request(
        self,
        session: AsyncSession,
        actor: Principal,
        approval_id: UUID,
        expected_action: str,
        expected_target: ApprovalTarget | tuple[str, UUID] | UUID,
        expected_revision: int | None,
        *,
        expected_payload_hash: str | None = None,
        expected_subject_version_id: UUID | None = None,
    ) -> ApprovalRequestSnapshot:
        """Tiêu thụ một lần (`APPROVED -> CONSUMED`) trong cùng transaction nghiệp vụ."""
        now = _require_aware(self._clock())
        repo = self._repository_factory(session)
        await self._require_active_actor(repo, actor)

        record = await repo.get_for_update(workspace_id=actor.workspace_id, approval_id=approval_id)
        if record is None:
            raise ApprovalError(404, "APPROVAL_NOT_FOUND", "Không tìm thấy yêu cầu phê duyệt.")

        if record.payload_hash == LEGACY_UNBOUND_HASH or record.schema_version < 1:
            if record.status in {
                ApprovalStatus.PENDING.value,
                ApprovalStatus.APPROVED.value,
            }:
                await self._persist_terminal_before_409(
                    session=session,
                    principal=actor,
                    record=record,
                    target_status=ApprovalStatus.STALE,
                    reason="Yêu cầu legacy thiếu ràng buộc SEC-21.",
                    now=now,
                    audit_action="approval.stale",
                )
            raise ApprovalError(
                409,
                "APPROVAL_LEGACY_UNBOUND",
                "Yêu cầu approval legacy không được phép thực thi.",
            )

        if record.status == ApprovalStatus.CONSUMED.value or record.consumed_at is not None:
            raise ApprovalError(
                409, "APPROVAL_ALREADY_CONSUMED", "Yêu cầu phê duyệt này đã được sử dụng."
            )
        if record.status == ApprovalStatus.PENDING.value:
            raise ApprovalError(
                409, "APPROVAL_NOT_APPROVED", "Yêu cầu chưa được checker độc lập phê duyệt."
            )
        if record.status != ApprovalStatus.APPROVED.value:
            raise ApprovalError(
                409,
                "APPROVAL_INVALID_STATE",
                f"Yêu cầu đang ở trạng thái {record.status}, không thể thực thi.",
            )

        if (
            record.decided_by is None
            or record.decided_by == record.requested_by
            or (
                record.requested_by_user_id is not None
                and record.decided_by_user_id == record.requested_by_user_id
            )
        ):
            raise ApprovalError(
                403,
                "APPROVAL_SELF_APPROVAL_FORBIDDEN",
                "Phê duyệt vi phạm nguyên tắc maker-checker.",
            )

        if record.expires_at is not None and record.expires_at <= now:
            await self._persist_terminal_before_409(
                session=session,
                principal=actor,
                record=record,
                target_status=ApprovalStatus.EXPIRED,
                reason="Yêu cầu phê duyệt đã hết hạn trước khi thực thi.",
                now=now,
                audit_action="approval.expired",
            )
            raise ApprovalError(409, "APPROVAL_EXPIRED", "Yêu cầu phê duyệt đã hết hạn.")

        # Kiểm tra revocation trước consume: checker vẫn phải ACTIVE và còn quyền lúc thực thi.
        checker_state = await repo.get_actor_state(
            workspace_id=actor.workspace_id,
            membership_id=record.decided_by,
        )
        capability = ApprovalPolicy.checker_capability(record.action)
        if (
            checker_state is None
            or not checker_state.is_active
            or not _has_permission(checker_state.roles, capability)
        ):
            raise ApprovalError(
                403,
                "APPROVAL_CHECKER_REVOKED",
                "Quyền của người phê duyệt đã bị thu hồi trước khi thực thi.",
            )

        # Kiểm tra khớp scope/revision/version/hash; nếu lệch -> ghi STALE bền vững trước 409.
        expected_subject_type: str | None = None
        expected_subject_id: UUID
        resolved_payload_hash = expected_payload_hash
        resolved_subject_version_id = expected_subject_version_id

        if isinstance(expected_target, ApprovalTarget):
            expected_subject_type = expected_target.subject_type.strip()
            expected_subject_id = expected_target.subject_id
            if resolved_subject_version_id is None:
                resolved_subject_version_id = expected_target.subject_version_id
            if resolved_payload_hash is None and expected_target.payload is not None:
                _, resolved_payload_hash = _build_canonical_payload(expected_target)
        elif isinstance(expected_target, tuple):
            expected_subject_type, expected_subject_id = expected_target
            expected_subject_type = expected_subject_type.strip()
        else:
            expected_subject_id = expected_target

        mismatch_reasons: list[str] = []
        if record.action != expected_action:
            mismatch_reasons.append("action")
        if expected_subject_type is not None and record.subject_type != expected_subject_type:
            mismatch_reasons.append("subject_type")
        if record.subject_id != expected_subject_id:
            mismatch_reasons.append("subject_id")
        if record.expected_revision != expected_revision:
            mismatch_reasons.append("expected_revision")
        if (
            resolved_subject_version_id is not None
            and record.subject_version_id != resolved_subject_version_id
        ):
            mismatch_reasons.append("subject_version_id")
        if resolved_payload_hash is not None and record.payload_hash != resolved_payload_hash:
            mismatch_reasons.append("payload_hash")

        if mismatch_reasons:
            stale_reason = "Đối tượng hoặc phiên bản đã thay đổi sau khi phê duyệt: " + ", ".join(
                mismatch_reasons
            )
            await self._persist_terminal_before_409(
                session=session,
                principal=actor,
                record=record,
                target_status=ApprovalStatus.STALE,
                reason=stale_reason,
                now=now,
                audit_action="approval.stale",
            )
            raise ApprovalError(409, "APPROVAL_STALE", stale_reason)

        await repo.mark_consumed(record, consumed_at=now)
        _record_audit_on_session(
            session,
            workspace_id=actor.workspace_id,
            actor_membership_id=actor.membership_id,
            action="approval.consumed",
            target_id=record.id,
            reason=f"Thực thi {record.action}",
            before_state={"status": ApprovalStatus.APPROVED.value},
            after_state={
                "status": ApprovalStatus.CONSUMED.value,
                "consumed_at": now.isoformat(),
                "payload_hash": record.payload_hash,
            },
            created_at=now,
        )
        _enqueue_approval_transition(
            session,
            record=record,
            event_type="approval.consumed",
            previous_status=ApprovalStatus.APPROVED.value,
            status=ApprovalStatus.CONSUMED,
            reason=f"Thực thi {record.action}",
            occurred_at=now,
        )
        return _to_snapshot(record)


__all__ = [
    "ApprovalError",
    "ApprovalRequestSnapshot",
    "ApprovalService",
    "ApprovalTarget",
]
