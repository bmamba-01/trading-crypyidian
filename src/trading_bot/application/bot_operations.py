"""Service vận hành bot dùng chung cho Admin API và Telegram (MB-07a, ruling 31–34).

Một control plane: pause/resume bot và kill/release workspace ủy quyền nguyên vẹn cho
`BotRuntimeControlService` của MB-05 (quyền ruling 20/30, MFA gần đây, lý do,
`expected_revision`, L1, audit kể cả noop/từ chối). Service này thêm:

- đọc trạng thái bot/workspace: cần `bot:read`; bot ngoài scope RLS, khác workspace hoặc thiếu
  grant đều là `BOT_NOT_FOUND` (SEC-19);
- disable bot (ruling 29, 34): chỉ owner + MFA gần đây + lý do; trong **một** transaction: guard
  phẳng (L1 rồi đếm) → khóa account → `status = DISABLED` → audit. Bị từ chối thì audit ở
  transaction riêng (transaction chính đã rollback).

Kênh gọi (router HTTP, handler Telegram) không mở session DB; chỉ gọi các phương thức ở đây.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, TypeVar
from uuid import UUID, uuid4

from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from trading_bot.adapters.database.errors import is_transient_database_error
from trading_bot.adapters.database.repositories.admin_lifecycle_guard import (
    AdminLifecycleScopeDenied,
)
from trading_bot.adapters.database.repositories.bot_grants import BotGrantRepository
from trading_bot.adapters.database.repositories.bot_operations import (
    BotIdentityRow,
    BotOperationsRepository,
    BotRuntimeRow,
    WorkspaceControlRow,
)
from trading_bot.admin.approval_service import ApprovalError, ApprovalService, ApprovalTarget
from trading_bot.application.bot_lifecycle_guard import BotLifecycleGuard, BotNotFlatError
from trading_bot.application.bot_runtime_control import (
    BotRuntimeControlError,
    BotRuntimeControlService,
)
from trading_bot.application.operational_alert_outbox import enqueue_operational_alert
from trading_bot.application.outbox import UnitOfWork
from trading_bot.auth.action_challenge import (
    ACTION_BOT_ENABLE,
    ActionChallengeError,
    ActionChallengeService,
    StepUpProof,
    bot_enable_payload,
    verify_service_step_up,
)
from trading_bot.auth.bot_policy import BotPermission
from trading_bot.auth.policy import Principal, Role
from trading_bot.auth.service import RECENT_MFA_LIFETIME
from trading_bot.domain.execution.runtime_control import (
    BotControlResult,
    BotEntryState,
    WorkspaceControlResult,
    WorkspaceKillState,
)

logger = logging.getLogger(__name__)
_T = TypeVar("_T")
# Lỗi DB tạm thời (lock/statement timeout, ruling 40): thử lại sau, không phải lỗi dữ liệu.
UNAVAILABLE = "RUNTIME_CONTROL_UNAVAILABLE"


@dataclass(frozen=True, slots=True)
class BotRuntimeStatus:
    """Trạng thái vận hành một bot; không chứa account/secret/lease token."""

    bot_id: UUID
    name: str
    status: str
    entry_state: BotEntryState
    control_revision: int
    readiness: str | None
    readiness_reason_code: str | None
    workspace_kill_state: WorkspaceKillState
    workspace_control_revision: int
    # CRY-231 (CK-12): thông tin lease, heartbeat và mốc tick gần nhất phục vụ giám sát.
    lease_owner: str | None = None
    lease_expires_at: datetime | None = None
    heartbeat_at: datetime | None = None
    last_tick_at: datetime | None = None

    @property
    def lease(self) -> dict[str, Any] | None:
        if self.lease_owner is None and self.lease_expires_at is None:
            return None
        return {
            "owner": self.lease_owner,
            "expires_at": self.lease_expires_at.isoformat() if self.lease_expires_at else None,
        }

    @property
    def entry_allowed(self) -> bool:
        """Gợi ý hiển thị; runtime vẫn đọc lại control trong transaction entry (ruling 27)."""
        return (
            self.status == "ENABLED"
            and self.entry_state is BotEntryState.ENABLED
            and self.workspace_kill_state is WorkspaceKillState.ACTIVE
            and self.readiness == "READY"
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.bot_id),
            "name": self.name,
            "status": self.status,
            "entry_state": self.entry_state.value,
            "control_revision": self.control_revision,
            "readiness": self.readiness,
            "readiness_reason_code": self.readiness_reason_code,
            "workspace_kill_state": self.workspace_kill_state.value,
            "workspace_control_revision": self.workspace_control_revision,
            "entry_allowed": self.entry_allowed,
            "lease": self.lease,
            "lease_owner": self.lease_owner,
            "lease_expires_at": (
                self.lease_expires_at.isoformat() if self.lease_expires_at else None
            ),
            "heartbeat_at": self.heartbeat_at.isoformat() if self.heartbeat_at else None,
            "last_tick_at": self.last_tick_at.isoformat() if self.last_tick_at else None,
        }


@dataclass(frozen=True, slots=True)
class WorkspaceRuntimeStatus:
    workspace_id: UUID
    kill_state: WorkspaceKillState
    revision: int
    bots: tuple[BotRuntimeStatus, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": str(self.workspace_id),
            "kill_state": self.kill_state.value,
            "revision": self.revision,
            "bots": [bot.as_dict() for bot in self.bots],
        }


@dataclass(frozen=True, slots=True)
class BotDisableResult:
    bot_id: UUID
    status: str
    changed: bool

    def as_dict(self) -> dict[str, Any]:
        return {"id": str(self.bot_id), "status": self.status, "changed": self.changed}


@dataclass(frozen=True, slots=True)
class BotEnableResult:
    bot_id: UUID
    status: str
    changed: bool

    def as_dict(self) -> dict[str, Any]:
        return {"id": str(self.bot_id), "status": self.status, "changed": self.changed}


class BotOperationsService:
    """Factory theo principal; không giữ state giữa các request."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        control_service: BotRuntimeControlService | None = None,
        clock: Callable[[], datetime] | None = None,
        unit_of_work_factory: Callable[..., Any] = UnitOfWork,
        operations_repository_factory: Callable[[Any], Any] = BotOperationsRepository,
        grant_repository_factory: Callable[[Any], Any] = BotGrantRepository,
        lifecycle_guard_factory: Callable[[Any], Any] = BotLifecycleGuard,
        action_challenge_service: ActionChallengeService | None = None,
        require_action_step_up: bool = False,
        approval_service: ApprovalService | None = None,
    ) -> None:
        self._sessions = sessions
        self._clock = clock or (lambda: datetime.now(UTC))
        self._action_challenge_service = action_challenge_service
        self._require_action_step_up = require_action_step_up
        self._approval_service = approval_service
        self._control = control_service or BotRuntimeControlService(
            sessions,
            clock=self._clock,
            action_challenge_service=action_challenge_service,
            require_action_step_up=require_action_step_up,
            approval_service=approval_service,
        )
        self._unit_of_work_factory = unit_of_work_factory
        self._operations_repository_factory = operations_repository_factory
        self._grant_repository_factory = grant_repository_factory
        self._lifecycle_guard_factory = lifecycle_guard_factory

    def for_principal(self, principal: Principal) -> PrincipalBotOperations:
        return PrincipalBotOperations(self, principal)


class PrincipalBotOperations:
    """Thao tác vận hành của một principal đã xác thực (web hoặc Telegram)."""

    def __init__(self, service: BotOperationsService, principal: Principal) -> None:
        self._service = service
        self._principal = principal
        self._control = service._control.for_principal(principal)

    # --- control: ủy quyền MB-05 -----------------------------------------------------------
    async def pause_bot(self, bot_id: UUID, reason: str) -> BotControlResult:
        return await self._mutation(self._control.pause_bot(bot_id, reason), bot_id, "bot_instance")

    async def resume_bot(
        self,
        bot_id: UUID,
        reason: str,
        expected_revision: int | None,
        *,
        approval_id: UUID | None = None,
    ) -> BotControlResult:
        return await self._mutation(
            self._control.resume_bot(bot_id, reason, expected_revision, approval_id=approval_id),
            bot_id,
            "bot_instance",
        )

    async def kill_workspace(self, reason: str) -> WorkspaceControlResult:
        return await self._mutation(
            self._control.pause_workspace(reason), self._principal.workspace_id, "workspace"
        )

    async def release_workspace(
        self,
        reason: str,
        expected_revision: int | None,
        *,
        approval_id: UUID | None = None,
    ) -> WorkspaceControlResult:
        return await self._mutation(
            self._control.release_workspace(reason, expected_revision, approval_id=approval_id),
            self._principal.workspace_id,
            "workspace",
        )

    # --- đọc trạng thái ------------------------------------------------------------------
    async def list_bots(self) -> list[BotRuntimeStatus]:
        return await self._read(self._list_bots())

    async def bot_status(self, bot_id: UUID) -> BotRuntimeStatus:
        return await self._read(self._bot_status(bot_id))

    async def bot_control_permissions(self, bot_id: UUID) -> frozenset[BotPermission]:
        """Trả quyền pause/resume hiệu lực cho bot sau khi kiểm tra grant và phạm vi đọc."""
        return await self._read(self._bot_control_permissions(bot_id))

    async def workspace_status(self) -> WorkspaceRuntimeStatus:
        return await self._read(self._workspace_status())

    async def _list_bots(self) -> list[BotRuntimeStatus]:
        async with self._uow() as uow:
            repository = self._service._operations_repository_factory(uow.session)
            workspace = await repository.workspace_control(self._principal.workspace_id)
            result = []
            for row in await repository.list_bots(self._principal.workspace_id):
                if await self._can_read(uow, row.bot_id):
                    runtime = await repository.bot_runtime(self._principal.workspace_id, row.bot_id)
                    result.append(_status(row, runtime, workspace))
            return result

    async def _bot_status(self, bot_id: UUID) -> BotRuntimeStatus:
        async with self._uow(bot_id) as uow:
            repository = self._service._operations_repository_factory(uow.session)
            row = await repository.get_bot(self._principal.workspace_id, bot_id)
            if row is None or not await self._can_read(uow, bot_id):
                raise BotRuntimeControlError("BOT_NOT_FOUND")
            runtime = await repository.bot_runtime(self._principal.workspace_id, bot_id)
            workspace = await repository.workspace_control(self._principal.workspace_id)
            return _status(row, runtime, workspace)

    async def _bot_control_permissions(self, bot_id: UUID) -> frozenset[BotPermission]:
        async with self._uow(bot_id) as uow:
            repository = self._service._operations_repository_factory(uow.session)
            row = await repository.get_bot(self._principal.workspace_id, bot_id)
            if row is None or not await self._can_read(uow, bot_id):
                raise BotRuntimeControlError("BOT_NOT_FOUND")
            grants = self._service._grant_repository_factory(uow.session)
            allowed: set[BotPermission] = set()
            for permission in (BotPermission.RUNTIME_PAUSE, BotPermission.RUNTIME_RESUME):
                try:
                    await grants.require(self._principal, bot_id=bot_id, permission=permission)
                except PermissionError:
                    continue
                allowed.add(permission)
            return frozenset(allowed)

    async def _workspace_status(self) -> WorkspaceRuntimeStatus:
        bots = await self._list_bots()
        async with self._uow() as uow:
            workspace = await self._service._operations_repository_factory(
                uow.session
            ).workspace_control(self._principal.workspace_id)
        return WorkspaceRuntimeStatus(
            self._principal.workspace_id, workspace.kill_state, workspace.revision, tuple(bots)
        )

    # --- disable (ruling 29, 34) ---------------------------------------------------------
    async def disable_bot(self, bot_id: UUID, reason: str) -> BotDisableResult:
        correlation_id = uuid4()
        principal = self._principal
        try:
            if Role.OWNER not in principal.roles:
                raise BotRuntimeControlError("CONTROL_PERMISSION_DENIED")
            self._require_recent_mfa()
            if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
                raise BotRuntimeControlError("CONTROL_REASON_REQUIRED")
            async with self._uow(bot_id, correlation_id) as uow:
                repository = self._service._operations_repository_factory(uow.session)
                row = await repository.get_bot(principal.workspace_id, bot_id)
                if row is None:
                    raise BotRuntimeControlError("BOT_NOT_FOUND")
                changed = False
                if row.status != "DISABLED":
                    # L1 rồi đếm; cùng transaction với lệnh ghi account (ruling 29).
                    try:
                        await self._service._lifecycle_guard_factory(
                            uow.session
                        ).ensure_flat_for_disable(principal.workspace_id, bot_id)
                    except AdminLifecycleScopeDenied:
                        raise BotRuntimeControlError("CONTROL_PERMISSION_DENIED") from None
                    changed = await repository.disable_account(
                        principal.workspace_id, row.account_id
                    )
                uow.record_audit(
                    action="bot.disabled" if changed else "bot.disabled.noop",
                    target_type="bot_instance",
                    target_id=bot_id,
                    reason=reason,
                    before_state={"status": row.status},
                    after_state={"status": "DISABLED"},
                )
                if changed:
                    enqueue_operational_alert(
                        uow,
                        event_type="bot.disabled",
                        aggregate_type="bot_instance",
                        aggregate_id=bot_id,
                        occurred_at=self._service._clock(),
                        correlation_id=correlation_id,
                        idempotency_key=f"ops-alert:bot-disabled:{bot_id}:{correlation_id}",
                        reason=reason,
                        extra_payload={"bot_id": str(bot_id), "status": "DISABLED"},
                    )
                return BotDisableResult(bot_id, "DISABLED", changed)
        except (BotRuntimeControlError, BotNotFlatError) as error:
            await self._audit_disable_denied(bot_id, error.reason_code, correlation_id)
            raise
        except LookupError:
            await self._audit_disable_denied(bot_id, "BOT_NOT_FOUND", correlation_id)
            raise BotRuntimeControlError("BOT_NOT_FOUND") from None
        except DBAPIError as error:
            if not is_transient_database_error(error):
                raise
            # Chờ L1 quá `lock_timeout` (55P03, ruling 40): không treo, không lộ chi tiết DB.
            await self._audit_disable_denied(bot_id, UNAVAILABLE, correlation_id)
            raise BotRuntimeControlError(UNAVAILABLE) from None

    async def enable_bot(
        self,
        bot_id: UUID,
        reason: str,
        *,
        step_up: StepUpProof | None = None,
        approval_id: UUID | None = None,
    ) -> BotEnableResult:
        """Bật lại account PAPER chỉ khi runtime, control, incident và config đã đối soát."""
        correlation_id = uuid4()
        principal = self._principal
        try:
            if Role.OWNER not in principal.roles:
                raise BotRuntimeControlError("CONTROL_PERMISSION_DENIED")
            if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
                raise BotRuntimeControlError("CONTROL_REASON_REQUIRED")
            try:
                await verify_service_step_up(
                    principal,
                    action_challenge_service=self._service._action_challenge_service,
                    require_action_step_up=self._service._require_action_step_up,
                    action=ACTION_BOT_ENABLE,
                    payload=bot_enable_payload(bot_id=bot_id, reason=reason),
                    step_up=step_up,
                    fallback_recent_mfa=self._require_recent_mfa,
                )
            except ActionChallengeError as error:
                raise BotRuntimeControlError(error.code) from None
            async with self._uow(bot_id, correlation_id) as uow:
                repository = self._service._operations_repository_factory(uow.session)
                row = await repository.get_bot(principal.workspace_id, bot_id)
                if row is None:
                    raise BotRuntimeControlError("BOT_NOT_FOUND")
                await self._service._lifecycle_guard_factory(uow.session).lock_workspace_for_enable(
                    principal.workspace_id
                )
                snapshot = await repository.enable_snapshot(principal.workspace_id, bot_id)
                if snapshot.account_status == "ENABLED" and snapshot.bot_status == "ENABLED":
                    uow.record_audit(
                        action="bot.enabled.noop",
                        target_type="bot_instance",
                        target_id=bot_id,
                        reason=reason,
                        before_state={"status": "ENABLED"},
                        after_state={"status": "ENABLED"},
                    )
                    return BotEnableResult(bot_id, "ENABLED", False)
                precondition_error = _enable_snapshot_error(snapshot)
                if precondition_error is not None:
                    raise BotRuntimeControlError(precondition_error)
                if self._service._approval_service is not None:
                    if approval_id is None:
                        raise ApprovalError(
                            409,
                            "APPROVAL_REQUIRED",
                            "Thao tác bật lại bot cần phê duyệt hai người (SEC-21).",
                        )
                    await self._service._approval_service.consume_request(
                        uow.session,
                        principal,
                        approval_id,
                        expected_action=ACTION_BOT_ENABLE,
                        expected_target=ApprovalTarget(
                            action=ACTION_BOT_ENABLE,
                            subject_type="bot_instance",
                            subject_id=bot_id,
                            payload={"bot_id": str(bot_id)},
                        ),
                        expected_revision=None,
                    )
                changed = await repository.enable_account(principal.workspace_id, row.account_id)
                uow.record_audit(
                    action="bot.enabled" if changed else "bot.enabled.noop",
                    target_type="bot_instance",
                    target_id=bot_id,
                    reason=reason,
                    before_state={"status": "DISABLED"},
                    after_state={"status": "ENABLED"},
                )
                if changed:
                    enqueue_operational_alert(
                        uow,
                        event_type="bot.enabled",
                        aggregate_type="bot_instance",
                        aggregate_id=bot_id,
                        occurred_at=self._service._clock(),
                        correlation_id=correlation_id,
                        idempotency_key=f"ops-alert:bot-enabled:{bot_id}:{correlation_id}",
                        reason=reason,
                        extra_payload={"bot_id": str(bot_id), "status": "ENABLED"},
                    )
                return BotEnableResult(bot_id, "ENABLED", changed)
        except BotRuntimeControlError as error:
            await self._audit_enable_denied(bot_id, error.reason_code, correlation_id)
            raise
        except LookupError:
            await self._audit_enable_denied(bot_id, "BOT_NOT_FOUND", correlation_id)
            raise BotRuntimeControlError("BOT_NOT_FOUND") from None
        except DBAPIError as error:
            if not is_transient_database_error(error):
                raise
            await self._audit_enable_denied(bot_id, UNAVAILABLE, correlation_id)
            raise BotRuntimeControlError(UNAVAILABLE) from None

    # --- nội bộ --------------------------------------------------------------------------
    async def _mutation(self, call: Awaitable[_T], target_id: UUID, target_type: str) -> _T:
        """Fix round 1 (Important #1): lỗi DB tạm thời 55P03/57014 → `RUNTIME_CONTROL_UNAVAILABLE`.

        Control service MB-05 chỉ dịch lỗi domain; `pg_advisory_xact_lock` hết `lock_timeout`
        ném `DBAPIError` thô (transaction chính đã rollback). Ở đây ghi audit từ chối ở transaction
        riêng rồi ném lỗi có mã, **không** giữ chuỗi exception (câu SQL/params, ruling 41).
        """
        try:
            return await call
        except DBAPIError as error:
            if not is_transient_database_error(error):
                raise
        await self._audit_control_unavailable(target_id, target_type)
        raise BotRuntimeControlError(UNAVAILABLE) from None

    @staticmethod
    async def _read(call: Awaitable[_T]) -> _T:
        try:
            return await call
        except DBAPIError as error:
            if not is_transient_database_error(error):
                raise
        raise BotRuntimeControlError(UNAVAILABLE) from None

    async def _audit_control_unavailable(self, target_id: UUID, target_type: str) -> None:
        try:
            async with self._uow() as uow:
                uow.record_audit(
                    action="bot.runtime.control_denied",
                    target_type=target_type,
                    target_id=target_id,
                    reason=UNAVAILABLE,
                )
        except SQLAlchemyError:
            # DB vẫn không phản hồi: không để lỗi audit che mã lỗi trả cho người dùng.
            logger.warning("Không ghi được audit control_denied; code=%s", UNAVAILABLE)

    def _uow(self, bot_id: UUID | None = None, correlation_id: UUID | None = None) -> Any:
        return self._service._unit_of_work_factory(
            self._service._sessions,
            workspace_id=self._principal.workspace_id,
            bot_id=bot_id,
            actor_membership_id=self._principal.membership_id,
            request_id=correlation_id,
        )

    async def _can_read(self, uow: Any, bot_id: UUID) -> bool:
        try:
            await self._service._grant_repository_factory(uow.session).require(
                self._principal, bot_id=bot_id, permission=BotPermission.READ
            )
        except PermissionError:
            return False
        return True

    def _require_recent_mfa(self) -> None:
        now = self._service._clock()
        verified = self._principal.mfa_verified_at
        if verified > now or now - verified > RECENT_MFA_LIFETIME:
            raise BotRuntimeControlError("RECENT_MFA_REQUIRED")

    async def _audit_disable_denied(
        self, bot_id: UUID, reason_code: str, correlation_id: UUID
    ) -> None:
        try:
            async with self._uow(None, correlation_id) as uow:
                uow.record_audit(
                    action="bot.lifecycle.disable_denied",
                    target_type="bot_instance",
                    target_id=bot_id,
                    reason=reason_code,
                )
        except SQLAlchemyError:
            logger.warning("Không ghi được audit disable_denied; code=%s", reason_code)

    async def _audit_enable_denied(
        self, bot_id: UUID, reason_code: str, correlation_id: UUID
    ) -> None:
        try:
            async with self._uow(None, correlation_id) as uow:
                uow.record_audit(
                    action="bot.lifecycle.enable_denied",
                    target_type="bot_instance",
                    target_id=bot_id,
                    reason=reason_code,
                )
        except SQLAlchemyError:
            logger.warning("Không ghi được audit enable_denied; code=%s", reason_code)


def _enable_snapshot_error(snapshot: Any) -> str | None:
    """Trả reason code cho precondition đầu tiên chưa đạt trong snapshot đã khóa."""
    if (
        snapshot.account_status != "DISABLED"
        or snapshot.bot_status != "DISABLED"
        or snapshot.mode != "PAPER"
        or snapshot.venue != "binance_usdm"
    ):
        return "BOT_ENABLE_ACCOUNT_STATE_INVALID"
    if snapshot.workspace_killed:
        return "BOT_ENABLE_WORKSPACE_KILLED"
    if (
        snapshot.readiness not in {"READY", "STANDBY"}
        or snapshot.activity_status != "VERIFIED"
        or snapshot.applied_bot_revision != snapshot.bot_revision
    ):
        return "BOT_ENABLE_RECONCILIATION_REQUIRED"
    if snapshot.open_incident:
        return "BOT_ENABLE_OPEN_INCIDENT"
    if not snapshot.published_config:
        return "BOT_ENABLE_CONFIG_REQUIRED"
    return None


def _status(
    row: BotIdentityRow, runtime: BotRuntimeRow, workspace: WorkspaceControlRow
) -> BotRuntimeStatus:
    return BotRuntimeStatus(
        bot_id=row.bot_id,
        name=row.name,
        status=row.status,
        entry_state=runtime.entry_state,
        control_revision=runtime.control_revision,
        readiness=runtime.readiness,
        readiness_reason_code=runtime.readiness_reason_code,
        workspace_kill_state=workspace.kill_state,
        workspace_control_revision=workspace.revision,
        lease_owner=runtime.lease_owner,
        lease_expires_at=runtime.lease_expires_at,
        heartbeat_at=runtime.heartbeat_at,
        last_tick_at=runtime.last_tick_at,
    )
