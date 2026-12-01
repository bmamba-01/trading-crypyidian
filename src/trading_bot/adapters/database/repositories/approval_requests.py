"""Repository PostgreSQL cho ledger `approval_request` (SEC-21)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast
from uuid import UUID, uuid4

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from trading_bot.adapters.database.models import (
    ApprovalRequest,
    RoleBinding,
    UserAccount,
    UserMembership,
)
from trading_bot.auth.policy import Role
from trading_bot.domain.approvals import ApprovalStatus, validate_status_transition


@dataclass(frozen=True, slots=True)
class ActorMembershipState:
    """Trạng thái xác thực hiện hành của actor trong DB tại thời điểm kiểm tra."""

    membership_id: UUID
    user_id: UUID
    workspace_id: UUID
    membership_status: str
    user_status: str
    roles: frozenset[Role]

    @property
    def is_active(self) -> bool:
        return self.membership_status == "ACTIVE" and self.user_status == "ACTIVE"


class ApprovalRequestRepository:
    """Truy cập `approval_request` với row-lock và không bao giờ DELETE ledger."""

    def __init__(self, session_or_uow: Any) -> None:
        self._session: AsyncSession = getattr(session_or_uow, "session", session_or_uow)

    async def create(
        self,
        *,
        workspace_id: UUID,
        bot_id: UUID | None,
        trading_account_id: UUID | None,
        action: str,
        environment: str,
        subject_type: str,
        subject_id: UUID,
        subject_version_id: UUID | None,
        base_version_id: UUID | None,
        expected_revision: int | None,
        canonical_payload: dict[str, Any],
        payload_hash: str,
        requested_by: UUID,
        requested_by_user_id: UUID,
        reason: str,
        created_at: datetime,
        expires_at: datetime,
        schema_version: int = 1,
        required_approvals: int = 1,
    ) -> ApprovalRequest:
        record = ApprovalRequest(
            id=uuid4(),
            created_at=created_at,
            workspace_id=workspace_id,
            bot_id=bot_id,
            trading_account_id=trading_account_id,
            action=action,
            environment=environment,
            subject_type=subject_type,
            subject_id=subject_id,
            subject_version_id=subject_version_id,
            base_version_id=base_version_id,
            expected_revision=expected_revision,
            canonical_payload=canonical_payload,
            payload_hash=payload_hash,
            schema_version=schema_version,
            required_approvals=required_approvals,
            requested_by=requested_by,
            requested_by_user_id=requested_by_user_id,
            decided_by=None,
            decided_by_user_id=None,
            status=ApprovalStatus.PENDING.value,
            reason=reason,
            decision_reason=None,
            decided_at=None,
            expires_at=expires_at,
            consumed_at=None,
        )
        self._session.add(record)
        await self._session.flush()
        return record

    async def get_by_id(self, *, workspace_id: UUID, approval_id: UUID) -> ApprovalRequest | None:
        return cast(
            ApprovalRequest | None,
            await self._session.scalar(
                select(ApprovalRequest).where(
                    ApprovalRequest.workspace_id == workspace_id,
                    ApprovalRequest.id == approval_id,
                )
            ),
        )

    async def get_for_update(
        self, *, workspace_id: UUID, approval_id: UUID
    ) -> ApprovalRequest | None:
        return cast(
            ApprovalRequest | None,
            await self._session.scalar(
                select(ApprovalRequest)
                .where(
                    ApprovalRequest.workspace_id == workspace_id,
                    ApprovalRequest.id == approval_id,
                )
                .with_for_update()
            ),
        )

    async def find_open_for_scope(
        self,
        *,
        workspace_id: UUID,
        action: str,
        subject_type: str,
        subject_id: UUID,
        for_update: bool = False,
    ) -> ApprovalRequest | None:
        stmt = select(ApprovalRequest).where(
            ApprovalRequest.workspace_id == workspace_id,
            ApprovalRequest.action == action,
            ApprovalRequest.subject_type == subject_type,
            ApprovalRequest.subject_id == subject_id,
            ApprovalRequest.status.in_(
                [ApprovalStatus.PENDING.value, ApprovalStatus.APPROVED.value]
            ),
        )
        if for_update:
            stmt = stmt.with_for_update()
        return cast(ApprovalRequest | None, await self._session.scalar(stmt))

    async def list_requests(
        self,
        *,
        workspace_id: UUID,
        status: str | None = None,
        action: str | None = None,
        subject_type: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ApprovalRequest]:
        stmt = select(ApprovalRequest).where(ApprovalRequest.workspace_id == workspace_id)
        if status is not None:
            stmt = stmt.where(ApprovalRequest.status == status)
        if action is not None:
            stmt = stmt.where(ApprovalRequest.action == action)
        if subject_type is not None:
            stmt = stmt.where(ApprovalRequest.subject_type == subject_type)
        stmt = stmt.order_by(desc(ApprovalRequest.created_at), desc(ApprovalRequest.id))
        stmt = stmt.limit(limit).offset(offset)
        result = await self._session.scalars(stmt)
        return list(result.all())

    async def get_actor_state(
        self, *, workspace_id: UUID, membership_id: UUID
    ) -> ActorMembershipState | None:
        row = (
            await self._session.execute(
                select(UserMembership, UserAccount)
                .join(UserAccount, UserAccount.id == UserMembership.user_id)
                .where(
                    UserMembership.workspace_id == workspace_id,
                    UserMembership.id == membership_id,
                )
            )
        ).first()
        if row is None:
            return None
        membership, user = row
        role_rows: Sequence[str] = (
            await self._session.scalars(
                select(RoleBinding.role).where(
                    RoleBinding.workspace_id == workspace_id,
                    RoleBinding.membership_id == membership_id,
                )
            )
        ).all()
        parsed_roles: set[Role] = set()
        for raw_role in role_rows:
            try:
                parsed_roles.add(Role(raw_role))
            except ValueError:
                continue
        return ActorMembershipState(
            membership_id=membership.id,
            user_id=user.id,
            workspace_id=membership.workspace_id,
            membership_status=membership.status,
            user_status=user.status,
            roles=frozenset(parsed_roles),
        )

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
        if status not in {ApprovalStatus.APPROVED, ApprovalStatus.REJECTED}:
            raise ValueError(f"Trạng thái quyết định không hợp lệ: {status.value}")
        validate_status_transition(record.status, status)
        record.status = status.value
        record.decided_by = decided_by
        record.decided_by_user_id = decided_by_user_id
        record.decision_reason = decision_reason
        record.decided_at = decided_at
        await self._session.flush()
        return record

    async def mark_consumed(
        self, record: ApprovalRequest, *, consumed_at: datetime
    ) -> ApprovalRequest:
        validate_status_transition(record.status, ApprovalStatus.CONSUMED)
        record.status = ApprovalStatus.CONSUMED.value
        record.consumed_at = consumed_at
        await self._session.flush()
        return record

    async def mark_stale(
        self, record: ApprovalRequest, *, reason: str | None = None
    ) -> ApprovalRequest:
        validate_status_transition(record.status, ApprovalStatus.STALE)
        record.status = ApprovalStatus.STALE.value
        if reason is not None:
            record.decision_reason = reason
        await self._session.flush()
        return record

    async def mark_expired(
        self, record: ApprovalRequest, *, reason: str | None = None
    ) -> ApprovalRequest:
        validate_status_transition(record.status, ApprovalStatus.EXPIRED)
        record.status = ApprovalStatus.EXPIRED.value
        if reason is not None:
            record.decision_reason = reason
        await self._session.flush()
        return record

    async def mark_cancelled(
        self, record: ApprovalRequest, *, reason: str | None = None
    ) -> ApprovalRequest:
        validate_status_transition(record.status, ApprovalStatus.CANCELLED)
        record.status = ApprovalStatus.CANCELLED.value
        if reason is not None:
            record.decision_reason = reason
        await self._session.flush()
        return record


__all__ = ["ActorMembershipState", "ApprovalRequestRepository"]
