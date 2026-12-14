"""Unit test cho SEC-21/Task6 (CRY-475): role/member và BotGrant approval."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from trading_bot.adapters.database.models import (
    ApprovalRequest,
    BotGrant,
    RoleBinding,
    UserMembership,
)
from trading_bot.adapters.database.repositories.approval_requests import ActorMembershipState
from trading_bot.admin import bot_grant_service as bot_grant_service_module
from trading_bot.admin import members_router as members_router_module
from trading_bot.admin.approval_service import (
    ApprovalError,
    ApprovalRequestSnapshot,
    ApprovalService,
    ApprovalTarget,
)
from trading_bot.admin.bot_grant_service import BotGrantAdminError, BotGrantAdminService
from trading_bot.admin.bot_grants_router import router as bot_grants_router
from trading_bot.auth.bot_policy import BotPermission
from trading_bot.auth.policy import (
    MfaMethod,
    Permission,
    Principal,
    Role,
    authorize,
    permissions_for_roles,
)
from trading_bot.auth.router import current_identity, require_csrf
from trading_bot.auth.service import AuthIdentity
from trading_bot.domain.approvals import (
    ACTION_BOT_GRANT_WRITE,
    ACTION_MEMBER_ROLE_WRITE,
    ApprovalDecision,
    ApprovalPolicy,
    ApprovalStatus,
    hash_approval_payload,
)


def _actor(
    workspace_id: UUID,
    roles: frozenset[Role],
    *,
    user_id: UUID | None = None,
    membership_id: UUID | None = None,
) -> Principal:
    return Principal(
        user_id=user_id or uuid4(),
        membership_id=membership_id or uuid4(),
        workspace_id=workspace_id,
        roles=roles,
        mfa_verified_at=datetime.now(UTC),
        mfa_method=MfaMethod.TOTP,
        session_id=uuid4(),
    )


def _consumed_snapshot(
    *,
    workspace_id: UUID,
    action: str,
    subject_type: str,
    subject_id: UUID,
    maker: Principal,
    checker: Principal,
) -> ApprovalRequestSnapshot:
    now = datetime.now(UTC)
    return ApprovalRequestSnapshot(
        id=uuid4(),
        workspace_id=workspace_id,
        action=action,
        environment="PAPER",
        subject_type=subject_type,
        subject_id=subject_id,
        subject_version_id=None,
        base_version_id=None,
        expected_revision=None,
        canonical_payload={},
        payload_hash="a" * 64,
        schema_version=1,
        required_approvals=1,
        requested_by=maker.membership_id,
        requested_by_user_id=maker.user_id,
        decided_by=checker.membership_id,
        decided_by_user_id=checker.user_id,
        status=ApprovalStatus.CONSUMED.value,
        reason="r",
        decision_reason="ok",
        created_at=now,
        decided_at=now,
        expires_at=None,
        consumed_at=now,
    )


def test_member_role_and_bot_grant_checker_capability_is_owner_only() -> None:
    ws = uuid4()
    owner = _actor(ws, frozenset({Role.OWNER}))
    risk_admin = _actor(ws, frozenset({Role.RISK_ADMIN}))
    strategy_admin = _actor(ws, frozenset({Role.STRATEGY_ADMIN}))
    operator = _actor(ws, frozenset({Role.OPERATOR}))

    for action in (ACTION_MEMBER_ROLE_WRITE, ACTION_BOT_GRANT_WRITE):
        cap = Permission(ApprovalPolicy.checker_capability(action))
        assert authorize(owner, cap) is True
        assert authorize(risk_admin, cap) is False
        assert authorize(strategy_admin, cap) is False
        assert authorize(operator, cap) is False

    # Giảm quyền: OWNER -> RISK_ADMIN -> ANALYST_REVIEWER
    assert permissions_for_roles([Role.RISK_ADMIN]).issubset(permissions_for_roles([Role.OWNER]))
    assert not permissions_for_roles([Role.OPERATOR]).issubset(
        permissions_for_roles([Role.ANALYST_REVIEWER])
    )


@dataclass
class _FakeMemberSession:
    membership: UserMembership
    bindings: list[RoleBinding]
    added: list[Any] = field(default_factory=list)
    deleted: list[Any] = field(default_factory=list)
    _call_idx: int = 0

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def delete(self, obj: Any) -> None:
        self.deleted.append(obj)

    async def scalar(self, _stmt: Any) -> Any:
        self._call_idx += 1
        if self._call_idx == 1:
            return self.membership
        return None

    async def scalars(self, stmt: Any) -> Any:
        bindings = self.bindings
        # CRY-237: đếm owner ACTIVE cần danh sách membership ACTIVE tương ứng với các binding owner.
        entity = (getattr(stmt, "column_descriptions", None) or [{}])[0].get("entity")
        if entity is UserMembership:
            rows: list[Any] = [
                UserMembership(
                    id=item.membership_id,
                    workspace_id=item.workspace_id,
                    user_id=uuid4(),
                    status="ACTIVE",
                )
                for item in bindings
            ]
        else:
            rows = list(bindings)

        class _Res:
            def all(self) -> list[Any]:
                return list(rows)

        return _Res()


def test_effective_role_increase_requires_approval_while_reduction_is_immediate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = uuid4()
    owner1 = _actor(ws, frozenset({Role.OWNER}))
    owner2 = _actor(ws, frozenset({Role.OWNER}))
    target_id = uuid4()
    membership = UserMembership(id=target_id, workspace_id=ws, user_id=uuid4(), status="ACTIVE")
    bindings = [
        RoleBinding(id=uuid4(), workspace_id=ws, membership_id=target_id, role="analyst_reviewer")
    ]

    @asynccontextmanager
    async def _fake_uow(*_args: Any, **_kwargs: Any) -> AsyncIterator[Any]:
        fake_sess = _FakeMemberSession(membership=membership, bindings=bindings)
        yield SimpleNamespace(
            session=fake_sess,
            enqueue=lambda _ev: None,
        )

    monkeypatch.setattr(members_router_module, "UnitOfWork", _fake_uow)
    monkeypatch.setattr(
        members_router_module,
        "revoke_membership_sessions",
        AsyncMock(return_value=[]),
    )

    app = FastAPI()
    app.include_router(members_router_module.router)
    app.state.session_factory = object()
    approval_svc = SimpleNamespace(
        consume_request=AsyncMock(
            return_value=_consumed_snapshot(
                workspace_id=ws,
                action=ACTION_MEMBER_ROLE_WRITE,
                subject_type="user_membership",
                subject_id=target_id,
                maker=owner1,
                checker=owner2,
            )
        )
    )
    app.state.approval_service = approval_svc
    app.dependency_overrides[current_identity] = lambda: AuthIdentity(
        principal=owner1, email="o1@test"
    )
    app.dependency_overrides[require_csrf] = lambda: AuthIdentity(principal=owner1, email="o1@test")

    client = TestClient(app)

    # 1. Tăng quyền (VIEWER -> OPERATOR) thiếu approval_id -> 409 APPROVAL_REQUIRED
    denied = client.patch(
        f"/api/v1/members/{target_id}/role",
        json={"role": Role.OPERATOR.value, "reason": "Nâng quyền trực ca"},
    )
    assert denied.status_code == 409
    assert denied.json()["detail"]["code"] == "APPROVAL_REQUIRED"
    assert len(bindings) == 1
    assert bindings[0].role == "analyst_reviewer"

    # 2. Có approval_id -> 200 & gọi consume_request đúng expected_payload_hash
    approval_id = uuid4()
    allowed = client.patch(
        f"/api/v1/members/{target_id}/role",
        json={
            "role": Role.OPERATOR.value,
            "reason": "Nâng quyền trực ca",
            "approval_id": str(approval_id),
        },
    )
    assert allowed.status_code == 200
    approval_svc.consume_request.assert_awaited_once()
    call_kwargs = approval_svc.consume_request.await_args.kwargs
    assert call_kwargs["expected_action"] == ACTION_MEMBER_ROLE_WRITE
    assert call_kwargs["expected_target"].payload == {
        "membership_id": str(target_id),
        "role": Role.OPERATOR.value,
    }

    # 3. Giảm quyền (OWNER -> ANALYST_REVIEWER, còn owner khác) -> không cần approval_id
    bindings[:] = [
        RoleBinding(id=uuid4(), workspace_id=ws, membership_id=target_id, role="owner"),
        RoleBinding(id=uuid4(), workspace_id=ws, membership_id=owner1.membership_id, role="owner"),
    ]
    approval_svc.consume_request.reset_mock()
    reduced = client.patch(
        f"/api/v1/members/{target_id}/role",
        json={"role": Role.ANALYST_REVIEWER.value, "reason": "Hạ quyền về chỉ xem"},
    )
    assert reduced.status_code == 200
    approval_svc.consume_request.assert_not_awaited()


@pytest.mark.asyncio
async def test_bot_grant_increase_requires_approval_and_revoke_is_immediate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = uuid4()
    bot_id = uuid4()
    member_id = uuid4()
    owner1 = _actor(ws, frozenset({Role.OWNER}))
    owner2 = _actor(ws, frozenset({Role.OWNER}))
    now = datetime.now(UTC)

    existing_grant: BotGrant | None = None

    class _FakeRepo:
        def __init__(self, _sess: Any) -> None:
            pass

        async def _unrevoked(self, **_kwargs: Any) -> BotGrant | None:
            return existing_grant

        async def grant(self, *_args: Any, **kwargs: Any) -> BotGrant:
            return BotGrant(
                id=uuid4(),
                workspace_id=ws,
                bot_id=kwargs["bot_id"],
                membership_id=kwargs["membership_id"],
                permission=kwargs["permission"].value,
                granted_by=owner1.membership_id,
                expires_at=kwargs["expires_at"],
                reason=kwargs["reason"],
                created_at=now,
            )

        async def revoke(self, *_args: Any, **_kwargs: Any) -> bool:
            return True

    @asynccontextmanager
    async def _fake_uow(*_args: Any, **_kwargs: Any) -> AsyncIterator[Any]:
        fake_sess = SimpleNamespace(scalar=AsyncMock(return_value=uuid4()))
        yield SimpleNamespace(session=fake_sess, request_id=uuid4())

    monkeypatch.setattr(bot_grant_service_module, "UnitOfWork", _fake_uow)
    monkeypatch.setattr(bot_grant_service_module, "BotGrantRepository", _FakeRepo)

    approval_svc = SimpleNamespace(
        consume_request=AsyncMock(
            return_value=_consumed_snapshot(
                workspace_id=ws,
                action=ACTION_BOT_GRANT_WRITE,
                subject_type="bot_grant",
                subject_id=bot_id,
                maker=owner1,
                checker=owner2,
            )
        )
    )
    svc = BotGrantAdminService(object(), approval_service=approval_svc)  # type: ignore[arg-type]

    # 1. Cấp mới thiếu approval_id -> 409 APPROVAL_REQUIRED
    with pytest.raises(BotGrantAdminError) as exc:
        await svc.grant(
            owner1,
            bot_id=bot_id,
            membership_id=member_id,
            permission=BotPermission.RUNTIME_PAUSE,
            reason="Cấp quyền pause",
            now=now,
        )
    assert exc.value.status_code == 409
    assert exc.value.code == "APPROVAL_REQUIRED"

    # 2. Cấp mới với approval_id -> thành công
    aid = uuid4()
    granted = await svc.grant(
        owner1,
        bot_id=bot_id,
        membership_id=member_id,
        permission=BotPermission.RUNTIME_PAUSE,
        reason="Cấp quyền pause",
        approval_id=aid,
        now=now,
    )
    assert granted["permission"] == BotPermission.RUNTIME_PAUSE.value
    approval_svc.consume_request.assert_awaited_once()

    # 3. Mở rộng thời hạn trên grant đang active -> cần approval
    existing_grant = BotGrant(
        id=uuid4(),
        workspace_id=ws,
        bot_id=bot_id,
        membership_id=member_id,
        permission=BotPermission.RUNTIME_PAUSE.value,
        granted_by=owner1.membership_id,
        expires_at=now + timedelta(days=5),
        reason="Cũ",
        created_at=now - timedelta(days=1),
    )
    with pytest.raises(BotGrantAdminError) as exc_ext:
        await svc.grant(
            owner1,
            bot_id=bot_id,
            membership_id=member_id,
            permission=BotPermission.RUNTIME_PAUSE,
            reason="Gia hạn thêm",
            expires_at=now + timedelta(days=30),
            now=now,
        )
    assert exc_ext.value.status_code == 409

    # 4. Thu hẹp thời hạn -> áp dụng ngay không cần approval
    approval_svc.consume_request.reset_mock()
    shortened = await svc.grant(
        owner1,
        bot_id=bot_id,
        membership_id=member_id,
        permission=BotPermission.RUNTIME_PAUSE,
        reason="Rút ngắn hạn",
        expires_at=now + timedelta(days=1),
        now=now,
    )
    assert shortened["permission"] == BotPermission.RUNTIME_PAUSE.value
    approval_svc.consume_request.assert_not_awaited()

    # 5. Revoke qua router -> áp dụng ngay không cần approval
    app = FastAPI()
    app.include_router(bot_grants_router)
    app.state.bot_grant_service = svc
    app.dependency_overrides[current_identity] = lambda: AuthIdentity(
        principal=owner1, email="o1@test"
    )
    app.dependency_overrides[require_csrf] = lambda: AuthIdentity(principal=owner1, email="o1@test")
    res = TestClient(app).post(
        "/api/v1/bot-grants/revoke",
        json={
            "bot_id": str(bot_id),
            "membership_id": str(member_id),
            "permission": BotPermission.RUNTIME_PAUSE.value,
            "reason": "Thu hồi cuối ca",
        },
    )
    assert res.status_code == 200
    assert res.json()["revoked"] is True


@pytest.mark.asyncio
async def test_same_user_different_membership_inactive_and_checker_revoke_blocked() -> None:
    ws = uuid4()
    shared_user = uuid4()
    maker = _actor(ws, frozenset({Role.OWNER}), user_id=shared_user)
    same_user_checker = _actor(ws, frozenset({Role.OWNER}), user_id=shared_user)
    other_checker = _actor(ws, frozenset({Role.OWNER}))
    now = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)

    record = ApprovalRequest(
        id=uuid4(),
        workspace_id=ws,
        action=ACTION_MEMBER_ROLE_WRITE,
        environment="PAPER",
        subject_type="user_membership",
        subject_id=uuid4(),
        subject_version_id=None,
        base_version_id=None,
        expected_revision=None,
        canonical_payload={"role": "operator"},
        payload_hash=hash_approval_payload({"role": "operator"}),
        schema_version=1,
        required_approvals=1,
        requested_by=maker.membership_id,
        requested_by_user_id=maker.user_id,
        status=ApprovalStatus.PENDING.value,
        reason="Nâng quyền",
        created_at=now,
        expires_at=now + timedelta(hours=1),
    )

    actor_states: dict[UUID, ActorMembershipState] = {
        maker.membership_id: ActorMembershipState(
            membership_id=maker.membership_id,
            user_id=maker.user_id,
            workspace_id=ws,
            membership_status="ACTIVE",
            user_status="ACTIVE",
            roles=frozenset({Role.OWNER}),
        ),
        same_user_checker.membership_id: ActorMembershipState(
            membership_id=same_user_checker.membership_id,
            user_id=same_user_checker.user_id,
            workspace_id=ws,
            membership_status="ACTIVE",
            user_status="ACTIVE",
            roles=frozenset({Role.OWNER}),
        ),
        other_checker.membership_id: ActorMembershipState(
            membership_id=other_checker.membership_id,
            user_id=other_checker.user_id,
            workspace_id=ws,
            membership_status="ACTIVE",
            user_status="ACTIVE",
            roles=frozenset({Role.OWNER}),
        ),
    }

    class _FakeRepo:
        def __init__(self, _sess: Any) -> None:
            pass

        async def get_actor_state(
            self, *, workspace_id: UUID, membership_id: UUID
        ) -> ActorMembershipState | None:
            state = actor_states.get(membership_id)
            return state if state and state.workspace_id == workspace_id else None

        async def get_for_update(
            self, *, workspace_id: UUID, approval_id: UUID
        ) -> ApprovalRequest | None:
            return (
                record if record.workspace_id == workspace_id and record.id == approval_id else None
            )

        async def mark_stale(self, rec: ApprovalRequest, *, reason: str) -> None:
            rec.status = ApprovalStatus.STALE.value
            rec.decision_reason = reason

    class _FakeSess:
        def add(self, _obj: Any) -> None:
            pass

    @asynccontextmanager
    async def _uow(*_args: Any, **_kwargs: Any) -> AsyncIterator[Any]:
        yield SimpleNamespace(session=_FakeSess(), commit=AsyncMock())

    svc = ApprovalService(
        object(),  # type: ignore[arg-type]
        unit_of_work_factory=_uow,
        repository_factory=lambda s: _FakeRepo(s),  # type: ignore[arg-type,return-value]
        clock=lambda: now,
        require_step_up=False,
    )

    # 1. Cùng user_id dù khác membership_id -> bị chặn self-approval
    with pytest.raises(ApprovalError) as self_err:
        await svc.decide_request(
            same_user_checker, record.id, ApprovalDecision.APPROVE, "Tự duyệt bằng nick 2"
        )
    assert self_err.value.code == "APPROVAL_SELF_APPROVAL_FORBIDDEN"

    # 2. Checker duyệt, sau đó bị hạ role về ANALYST_REVIEWER trước khi consume -> STALE / 409
    record.status = ApprovalStatus.APPROVED.value
    record.decided_by = other_checker.membership_id
    record.decided_by_user_id = other_checker.user_id
    record.decided_at = now
    actor_states[other_checker.membership_id] = ActorMembershipState(
        membership_id=other_checker.membership_id,
        user_id=other_checker.user_id,
        workspace_id=ws,
        membership_status="ACTIVE",
        user_status="ACTIVE",
        roles=frozenset({Role.ANALYST_REVIEWER}),
    )

    # Tránh lỗi _persist_terminal_before_409 khi test fake uow không có engine
    svc._persist_terminal_before_409 = AsyncMock()  # type: ignore[method-assign]
    with pytest.raises(ApprovalError) as rev_err:
        await svc.consume_request(
            _FakeSess(),  # type: ignore[arg-type]
            maker,
            record.id,
            expected_action=ACTION_MEMBER_ROLE_WRITE,
            expected_target=ApprovalTarget(
                action=ACTION_MEMBER_ROLE_WRITE,
                subject_type="user_membership",
                subject_id=record.subject_id,
            ),
            expected_revision=None,
            expected_payload_hash=record.payload_hash,
        )
    assert rev_err.value.status_code == 403
    assert rev_err.value.code == "APPROVAL_CHECKER_REVOKED"

    # 3. Membership inactive không thể duyệt
    actor_states[other_checker.membership_id] = ActorMembershipState(
        membership_id=other_checker.membership_id,
        user_id=other_checker.user_id,
        workspace_id=ws,
        membership_status="SUSPENDED",
        user_status="ACTIVE",
        roles=frozenset({Role.OWNER}),
    )
    record.status = ApprovalStatus.PENDING.value
    with pytest.raises(ApprovalError) as inact_err:
        await svc.decide_request(other_checker, record.id, ApprovalDecision.APPROVE, "Duyệt")
    assert inact_err.value.status_code == 403
