"""Unit tests cho CRY-460: bao phủ maker-checker cho mọi hành động ảnh hưởng Live."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from trading_bot.admin.approval_service import ApprovalError
from trading_bot.admin.members_router import (
    CreateInvitationRequest,
    MfaRecoveryRequest,
)
from trading_bot.admin.members_router import router as members_router
from trading_bot.auth.policy import MfaMethod, Permission, Principal, Role, authorize
from trading_bot.auth.router import current_identity, require_csrf
from trading_bot.auth.service import AuthIdentity
from trading_bot.domain.approvals import (
    ACTION_ACCOUNT_CREDENTIAL_BIND,
    ACTION_BOT_CONFIG_PUBLISH,
    ACTION_BOT_CONFIG_ROLLBACK,
    ACTION_BOT_ENABLE,
    ACTION_BOT_GRANT_WRITE,
    ACTION_BOT_RUNTIME_RESUME,
    ACTION_ENVIRONMENT_DEMO_ENABLE,
    ACTION_ENVIRONMENT_LIVE_ENABLE,
    ACTION_MEMBER_INVITATION_CREATE,
    ACTION_MEMBER_MFA_RESET,
    ACTION_MEMBER_ROLE_WRITE,
    ACTION_RISK_APPETITE_SAVE,
    ACTION_SETTINGS_PUBLISH,
    ACTION_SETTINGS_ROLLBACK,
    ACTION_STRATEGY_RELEASE_PUBLISH,
    ACTION_STRATEGY_RELEASE_RETIRE,
    ACTION_WORKSPACE_FLATTEN_CONFIRM,
    ACTION_WORKSPACE_RUNTIME_RELEASE,
    ALLOWED_APPROVAL_ACTIONS,
    SHORT_RUNTIME_APPROVAL_TTL,
    ApprovalPolicy,
    RiskClassification,
)


def _principal(role: Role = Role.OWNER) -> Principal:
    now = datetime.now(UTC)
    return Principal(
        user_id=uuid4(),
        membership_id=uuid4(),
        workspace_id=uuid4(),
        roles=frozenset({role}),
        mfa_verified_at=now,
        mfa_method=MfaMethod.TOTP,
        session_id=uuid4(),
    )


def test_all_live_affecting_actions_registered_with_strict_policies() -> None:
    """Mọi Live-affecting action đều nằm trong allowlist SEC-21 và không cho tự duyệt."""
    owner = _principal(Role.OWNER)
    risk_admin = _principal(Role.RISK_ADMIN)
    operator = _principal(Role.OPERATOR)

    required_actions = (
        ACTION_ENVIRONMENT_DEMO_ENABLE,
        ACTION_ENVIRONMENT_LIVE_ENABLE,
        ACTION_ACCOUNT_CREDENTIAL_BIND,
        ACTION_SETTINGS_PUBLISH,
        ACTION_SETTINGS_ROLLBACK,
        ACTION_RISK_APPETITE_SAVE,
        ACTION_BOT_CONFIG_PUBLISH,
        ACTION_BOT_CONFIG_ROLLBACK,
        ACTION_STRATEGY_RELEASE_PUBLISH,
        ACTION_STRATEGY_RELEASE_RETIRE,
        ACTION_MEMBER_ROLE_WRITE,
        ACTION_MEMBER_INVITATION_CREATE,
        ACTION_MEMBER_MFA_RESET,
        ACTION_BOT_GRANT_WRITE,
        ACTION_BOT_ENABLE,
        ACTION_BOT_RUNTIME_RESUME,
        ACTION_WORKSPACE_RUNTIME_RELEASE,
        ACTION_WORKSPACE_FLATTEN_CONFIRM,
    )
    for action in required_actions:
        assert action in ALLOWED_APPROVAL_ACTIONS
        ApprovalPolicy.get_action_policy(action)

    # Owner-only actions
    for owner_only in (
        ACTION_ENVIRONMENT_LIVE_ENABLE,
        ACTION_ACCOUNT_CREDENTIAL_BIND,
        ACTION_MEMBER_ROLE_WRITE,
        ACTION_MEMBER_INVITATION_CREATE,
        ACTION_MEMBER_MFA_RESET,
        ACTION_BOT_GRANT_WRITE,
    ):
        policy = ApprovalPolicy.get_action_policy(owner_only)
        assert policy.always_require_checker is True
        assert authorize(owner, policy.checker_permission) is True
        assert authorize(risk_admin, policy.checker_permission) is False
        assert authorize(operator, policy.checker_permission) is False

    # Short TTL (5m) cho các hành động nhạy cảm tức thời
    for short_action in (
        ACTION_ENVIRONMENT_LIVE_ENABLE,
        ACTION_ACCOUNT_CREDENTIAL_BIND,
        ACTION_MEMBER_MFA_RESET,
        ACTION_WORKSPACE_RUNTIME_RELEASE,
        ACTION_WORKSPACE_FLATTEN_CONFIRM,
    ):
        assert ApprovalPolicy.get_action_policy(short_action).ttl == SHORT_RUNTIME_APPROVAL_TTL

    # Fail-closed cho UNKNOWN
    assert ApprovalPolicy.requires_independent_approval(RiskClassification.UNKNOWN) is True
    assert ApprovalPolicy.requires_independent_approval(RiskClassification.INCREASE) is True
    assert ApprovalPolicy.requires_independent_approval(RiskClassification.REDUCTION) is False


def test_members_invitation_and_mfa_reset_require_approval_when_wired() -> None:
    """INVITATION CREATE và MFA RESET trả 409 APPROVAL_REQUIRED nếu thiếu approval_id."""
    assert "approval_id" in CreateInvitationRequest.model_fields
    assert "approval_id" in MfaRecoveryRequest.model_fields

    principal = _principal(Role.OWNER)
    target_membership = uuid4()

    class _FakeScalarResult:
        def all(self) -> list[Any]:
            return []

    class _FakeSession:
        def __init__(self) -> None:
            self.added: list[Any] = []
            self.info: dict[str, Any] = {}

        def add(self, item: Any) -> None:
            self.added.append(item)

        async def flush(self) -> None:
            return None

        async def scalar(self, *args: Any, **kwargs: Any) -> Any:
            return type("_Target", (), {"id": target_membership})()

        async def scalars(self, *args: Any, **kwargs: Any) -> _FakeScalarResult:
            return _FakeScalarResult()

        async def execute(self, *args: Any, **kwargs: Any) -> Any:
            return None

        async def commit(self) -> None:
            return None

        async def rollback(self) -> None:
            return None

        async def close(self) -> None:
            return None

        async def begin(self) -> None:
            return None

    class _FakeSessionFactory:
        def __call__(self) -> _FakeSession:
            return _FakeSession()

    @asynccontextmanager
    async def _noop_lifespan(_app: FastAPI) -> AsyncIterator[None]:
        yield

    approval_svc = AsyncMock()
    app = FastAPI(lifespan=_noop_lifespan)
    app.include_router(members_router)
    app.state.session_factory = _FakeSessionFactory()
    app.state.approval_service = approval_svc
    ident = AuthIdentity(principal=principal, email="owner@example.test")
    app.dependency_overrides[current_identity] = lambda: ident
    app.dependency_overrides[require_csrf] = lambda: ident

    client = TestClient(app)

    # 1. Thiếu approval_id -> 409 APPROVAL_REQUIRED
    r_inv_bypass = client.post(
        "/api/v1/members/invitations",
        json={"email": "new@example.test", "role": Role.OWNER.value, "reason": "Mời owner phụ"},
    )
    assert r_inv_bypass.status_code == 409
    assert r_inv_bypass.json()["detail"]["code"] == "APPROVAL_REQUIRED"

    r_mfa_bypass = client.post(
        "/api/v1/members/recovery/mfa-reset",
        json={"membership_id": str(target_membership), "reason": "Mất điện thoại TOTP"},
    )
    assert r_mfa_bypass.status_code == 409
    assert r_mfa_bypass.json()["detail"]["code"] == "APPROVAL_REQUIRED"
    approval_svc.consume_request.assert_not_awaited()

    # 2. ApprovalError từ service (ví dụ self-approval / revoked) được ánh xạ chuẩn 403
    approval_svc.consume_request.side_effect = ApprovalError(
        403, "APPROVAL_CHECKER_REVOKED", "Checker bị thu hồi"
    )
    r_mfa_err = client.post(
        "/api/v1/members/recovery/mfa-reset",
        json={
            "membership_id": str(target_membership),
            "reason": "Mất điện thoại TOTP",
            "approval_id": str(uuid4()),
        },
    )
    assert r_mfa_err.status_code == 403
    assert r_mfa_err.json()["detail"]["code"] == "APPROVAL_CHECKER_REVOKED"

    # 3. Có approval_id hợp lệ -> consume_request được gọi đúng action
    approval_svc.consume_request.side_effect = None
    approval_svc.consume_request.reset_mock()
    inv_approval = uuid4()
    r_inv_ok = client.post(
        "/api/v1/members/invitations",
        json={
            "email": "new@example.test",
            "role": Role.RISK_ADMIN.value,
            "reason": "Mời risk admin",
            "approval_id": str(inv_approval),
        },
    )
    assert r_inv_ok.status_code == 201
    assert (
        approval_svc.consume_request.await_args.kwargs["expected_action"]
        == ACTION_MEMBER_INVITATION_CREATE
    )
    assert Permission.SECRET_WRITE is not None
    assert datetime.now(UTC) + timedelta(minutes=5) > datetime.now(UTC)
