"""Unit tests cho SEC-21 Task 7: approval runtime release, environment policy và flatten."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from trading_bot.admin.approval_service import ApprovalError
from trading_bot.admin.bot_control_router import router as bot_control_router
from trading_bot.application.bot_operations import BotOperationsService
from trading_bot.application.bot_runtime_control import BotRuntimeControlService
from trading_bot.application.flatten_all import FlattenAllError, FlattenAllService
from trading_bot.auth.policy import MfaMethod, Permission, Principal, Role, authorize
from trading_bot.auth.router import current_identity, require_csrf
from trading_bot.auth.service import AuthIdentity
from trading_bot.domain.approvals import (
    ACTION_BOT_ENABLE,
    ACTION_BOT_RUNTIME_RESUME,
    ACTION_ENVIRONMENT_DEMO_ENABLE,
    ACTION_ENVIRONMENT_LIVE_ENABLE,
    ACTION_WORKSPACE_FLATTEN_CONFIRM,
    ACTION_WORKSPACE_RUNTIME_RELEASE,
    SHORT_RUNTIME_APPROVAL_TTL,
    ApprovalPolicy,
)
from trading_bot.domain.execution.flatten_all import FlattenBotSnapshot, FlattenSnapshot
from trading_bot.domain.execution.runtime_control import (
    BotControlResult,
    BotEntryState,
    WorkspaceControlResult,
    WorkspaceKillState,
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


class _FakeUow:
    def __init__(self, workspace_id: UUID | None = None) -> None:
        self.session = object()
        self.workspace_id = workspace_id or uuid4()
        self.audits: list[dict[str, Any]] = []
        self.outbox: list[Any] = []

    async def __aenter__(self) -> _FakeUow:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    def record_audit(self, **kwargs: Any) -> None:
        self.audits.append(kwargs)

    def enqueue(self, event: Any) -> None:
        self.outbox.append(event)


def test_runtime_and_environment_action_policies() -> None:
    """Kiểm tra capability matrix cho workspace_release, environment_demo/live và flatten_live."""
    owner = _principal(Role.OWNER)
    risk_admin = _principal(Role.RISK_ADMIN)
    operator = _principal(Role.OPERATOR)

    for action in (
        ACTION_WORKSPACE_RUNTIME_RELEASE,
        ACTION_WORKSPACE_FLATTEN_CONFIRM,
        ACTION_ENVIRONMENT_DEMO_ENABLE,
    ):
        policy = ApprovalPolicy.get_action_policy(action)
        assert policy.ttl == SHORT_RUNTIME_APPROVAL_TTL
        assert policy.always_require_checker is True
        assert authorize(owner, policy.checker_permission) is True
        assert authorize(risk_admin, policy.checker_permission) is True
        assert authorize(operator, policy.checker_permission) is False

    live_policy = ApprovalPolicy.get_action_policy(ACTION_ENVIRONMENT_LIVE_ENABLE)
    assert live_policy.ttl == SHORT_RUNTIME_APPROVAL_TTL
    assert live_policy.always_require_checker is True
    assert live_policy.checker_permission is Permission.MEMBER_WRITE
    assert authorize(owner, live_policy.checker_permission) is True
    assert authorize(risk_admin, live_policy.checker_permission) is False
    assert authorize(operator, live_policy.checker_permission) is False


@pytest.mark.asyncio
async def test_pause_and_kill_keep_fast_path_without_approval() -> None:
    """Pause bot và kill workspace vẫn hoạt động fast-path không cần approval."""
    principal = _principal(Role.RISK_ADMIN)
    bot_id = uuid4()
    uow = _FakeUow()

    class _FakeGrantRepo:
        async def require(self, *args: Any, **kwargs: Any) -> None:
            return None

    class _FakeControlRepo:
        async def append_bot_control(self, **kwargs: Any) -> BotControlResult:
            return BotControlResult(
                bot_id=bot_id,
                entry_state=BotEntryState.PAUSED,
                revision=2,
                changed=True,
                reason_code="OPERATOR_PAUSE",
            )

        async def append_workspace_control(self, **kwargs: Any) -> WorkspaceControlResult:
            return WorkspaceControlResult(
                workspace_id=principal.workspace_id,
                kill_state=WorkspaceKillState.KILLED,
                revision=3,
                changed=True,
                reason_code="WORKSPACE_KILL",
            )

    approval_svc = AsyncMock()

    async def _visible(*args: Any, **kwargs: Any) -> bool:
        return True

    svc = BotRuntimeControlService(
        None,
        unit_of_work_factory=lambda *a, **k: uow,
        control_repository_factory=lambda s: _FakeControlRepo(),
        grant_repository_factory=lambda s: _FakeGrantRepo(),
        bot_visibility=_visible,
        approval_service=approval_svc,
    ).for_principal(principal)

    paused = await svc.pause_bot(bot_id, "Cảnh báo thanh khoản")
    killed = await svc.pause_workspace("Kill khẩn cấp")
    assert paused.entry_state is BotEntryState.PAUSED
    assert killed.kill_state is WorkspaceKillState.KILLED
    approval_svc.consume_request.assert_not_awaited()


@pytest.mark.asyncio
async def test_resume_and_release_require_approval_and_bind_revision() -> None:
    """Resume bot & release workspace thiếu approval_id -> 409; có approval_id -> consume."""
    principal = _principal(Role.OWNER)
    bot_id = uuid4()
    approval_id = uuid4()
    uow = _FakeUow()

    class _FakeGrantRepo:
        async def require(self, *args: Any, **kwargs: Any) -> None:
            return None

    class _FakeControlRepo:
        async def append_bot_control(self, **kwargs: Any) -> BotControlResult:
            return BotControlResult(
                bot_id=bot_id,
                entry_state=BotEntryState.ENABLED,
                revision=4,
                changed=True,
                reason_code="OPERATOR_RESUME",
            )

        async def append_workspace_control(self, **kwargs: Any) -> WorkspaceControlResult:
            return WorkspaceControlResult(
                workspace_id=principal.workspace_id,
                kill_state=WorkspaceKillState.ACTIVE,
                revision=5,
                changed=True,
                reason_code="WORKSPACE_RELEASE",
            )

    approval_svc = AsyncMock()

    async def _visible(*args: Any, **kwargs: Any) -> bool:
        return True

    svc = BotRuntimeControlService(
        None,
        unit_of_work_factory=lambda *a, **k: uow,
        control_repository_factory=lambda s: _FakeControlRepo(),
        grant_repository_factory=lambda s: _FakeGrantRepo(),
        bot_visibility=_visible,
        approval_service=approval_svc,
    ).for_principal(principal)

    with pytest.raises(ApprovalError) as exc1:
        await svc.resume_bot(bot_id, "Mở lại", expected_revision=3)
    assert exc1.value.status_code == 409
    assert exc1.value.code == "APPROVAL_REQUIRED"

    with pytest.raises(ApprovalError) as exc2:
        await svc.release_workspace("Mở lại workspace", expected_revision=4)
    assert exc2.value.status_code == 409
    assert exc2.value.code == "APPROVAL_REQUIRED"

    resumed = await svc.resume_bot(bot_id, "Mở lại", expected_revision=3, approval_id=approval_id)
    assert resumed.entry_state is BotEntryState.ENABLED
    assert approval_svc.consume_request.await_args_list[0].kwargs["expected_action"] == (
        ACTION_BOT_RUNTIME_RESUME
    )
    assert approval_svc.consume_request.await_args_list[0].kwargs["expected_revision"] == 3

    released = await svc.release_workspace(
        "Mở lại workspace", expected_revision=4, approval_id=approval_id
    )
    assert released.kill_state is WorkspaceKillState.ACTIVE
    assert approval_svc.consume_request.await_args_list[1].kwargs["expected_action"] == (
        ACTION_WORKSPACE_RUNTIME_RELEASE
    )
    assert approval_svc.consume_request.await_args_list[1].kwargs["expected_revision"] == 4


@pytest.mark.asyncio
async def test_enable_bot_requires_approval_when_wired() -> None:
    """Enable bot thiếu approval_id -> 409; có approval_id -> consume ACTION_BOT_ENABLE."""
    principal = _principal(Role.OWNER)
    bot_id = uuid4()
    account_id = uuid4()
    uow = _FakeUow()

    class _Row:
        def __init__(self) -> None:
            self.account_id = account_id

    class _Snap:
        account_status = "DISABLED"
        bot_status = "DISABLED"
        mode = "PAPER"
        venue = "binance_usdm"
        workspace_killed = False
        readiness = "READY"
        activity_status = "VERIFIED"
        applied_bot_revision = 1
        bot_revision = 1
        open_incident = False
        published_config = True

    class _OpsRepo:
        async def get_bot(self, *args: Any, **kwargs: Any) -> _Row:
            return _Row()

        async def enable_snapshot(self, *args: Any, **kwargs: Any) -> _Snap:
            return _Snap()

        async def enable_account(self, *args: Any, **kwargs: Any) -> bool:
            return True

    class _Guard:
        async def lock_workspace_for_enable(self, *args: Any) -> None:
            return None

    approval_svc = AsyncMock()
    ops = BotOperationsService(
        None,  # type: ignore[arg-type]
        unit_of_work_factory=lambda *a, **k: uow,
        operations_repository_factory=lambda s: _OpsRepo(),
        lifecycle_guard_factory=lambda s: _Guard(),
        approval_service=approval_svc,
    ).for_principal(principal)

    with pytest.raises(ApprovalError) as exc:
        await ops.enable_bot(bot_id, "Khôi phục")
    assert exc.value.status_code == 409
    assert exc.value.code == "APPROVAL_REQUIRED"

    approval_id = uuid4()
    enabled = await ops.enable_bot(bot_id, "Khôi phục", approval_id=approval_id)
    assert enabled.status == "ENABLED"
    assert approval_svc.consume_request.await_args.kwargs["expected_action"] == ACTION_BOT_ENABLE


@pytest.mark.asyncio
async def test_flatten_confirm_blocks_bypass_and_snapshot_drift() -> None:
    """Flatten confirm chặn thiếu approval_id và chặn snapshot drift (409 FLATTEN_PREVIEW_STALE)."""
    principal = _principal(Role.OWNER)
    now = datetime.now(UTC)
    uow = _FakeUow()
    snap = FlattenSnapshot(workspace_id=principal.workspace_id, as_of=now, bots=())
    drift_snap = FlattenSnapshot(
        workspace_id=principal.workspace_id,
        as_of=now,
        bots=(
            FlattenBotSnapshot(
                bot_id=uuid4(),
                account_id=uuid4(),
                bot_control_revision=1,
                workspace_control_revision=1,
                targets=(),
            ),
        ),
    )
    current_snap = [snap]

    class _SnapProvider:
        async def capture(self, _uow: Any) -> FlattenSnapshot:
            return current_snap[0]

    from trading_bot.application.flatten_all import _preview_hash

    preview_id = uuid4()
    expires_at = now + timedelta(seconds=60)
    p_hash = _preview_hash(
        preview_id=preview_id,
        workspace_id=principal.workspace_id,
        membership_id=principal.membership_id,
        snapshot_hash=snap.content_hash,
        expires_at=expires_at,
    )

    class _Preview:
        id = preview_id
        snapshot_hash = snap.content_hash
        preview_hash = p_hash
        consumed_at = None
        snapshot_payload = {"bots": []}

        def __init__(self, exp: datetime) -> None:
            self.expires_at = exp

    preview_obj = _Preview(expires_at)

    class _Repo:
        async def get_operation_by_key(self, *args: Any, **kwargs: Any) -> None:
            return None

        async def get_preview_for_update(self, *args: Any, **kwargs: Any) -> _Preview:
            return preview_obj

        async def create_operation(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("Không được tạo operation khi bị chặn")

    approval_svc = AsyncMock()
    svc = FlattenAllService(
        None,
        snapshot_provider=_SnapProvider(),
        repository_factory=lambda s: _Repo(),
        unit_of_work_factory=lambda *a, **k: uow,
        clock=lambda: now,
        approval_service=approval_svc,
    ).for_principal(principal)

    with pytest.raises(ApprovalError) as exc1:
        await svc.confirm(
            preview_id=preview_id,
            preview_hash=p_hash,
            idempotency_key="idem-1",
            reason="Flatten khẩn",
        )
    assert exc1.value.status_code == 409
    assert exc1.value.code == "APPROVAL_REQUIRED"

    current_snap[0] = drift_snap
    with pytest.raises(FlattenAllError) as exc2:
        await svc.confirm(
            preview_id=preview_id,
            preview_hash=p_hash,
            idempotency_key="idem-1",
            reason="Flatten khẩn",
            approval_id=uuid4(),
        )
    assert exc2.value.reason_code == "FLATTEN_PREVIEW_STALE"
    approval_svc.consume_request.assert_not_awaited()


def test_bot_control_router_maps_approval_errors_and_passes_approval_id() -> None:
    """Router truyền approval_id và ánh xạ ApprovalError -> 409/403 đúng mã."""
    principal = _principal(Role.OWNER)
    bot_id = uuid4()
    approval_id = uuid4()
    preview_id = uuid4()

    class _FakeOps:
        def for_principal(self, _p: Principal) -> _FakeOps:
            return self

        async def resume_bot(
            self, _bot_id: UUID, _reason: str, _rev: int, *, approval_id: UUID | None = None
        ) -> BotControlResult:
            if approval_id is None:
                raise ApprovalError(409, "APPROVAL_REQUIRED", "Thiếu approval")
            return BotControlResult(
                bot_id=_bot_id,
                entry_state=BotEntryState.ENABLED,
                revision=2,
                changed=True,
                reason_code="OPERATOR_RESUME",
            )

        async def release_workspace(
            self, _reason: str, _rev: int, *, approval_id: UUID | None = None
        ) -> WorkspaceControlResult:
            if approval_id is None:
                raise ApprovalError(409, "APPROVAL_REQUIRED", "Thiếu approval")
            return WorkspaceControlResult(
                workspace_id=principal.workspace_id,
                kill_state=WorkspaceKillState.ACTIVE,
                revision=2,
                changed=True,
                reason_code="WORKSPACE_RELEASE",
            )

    class _FakeFlatten:
        def for_principal(self, _p: Principal) -> _FakeFlatten:
            return self

        async def confirm(
            self,
            *,
            preview_id: UUID,
            preview_hash: str,
            idempotency_key: str,
            reason: str,
            approval_id: UUID | None = None,
        ) -> Any:
            if approval_id is None:
                raise ApprovalError(403, "APPROVAL_CHECKER_REVOKED", "Checker bị thu hồi")
            return type(
                "_Res", (), {"operation_id": uuid4(), "status": "QUEUED", "created": True}
            )()

    @asynccontextmanager
    async def _noop_lifespan(_app: FastAPI) -> AsyncIterator[None]:
        yield

    app = FastAPI(lifespan=_noop_lifespan)
    app.include_router(bot_control_router)
    app.state.bot_operations_service = _FakeOps()
    app.state.flatten_all_service = _FakeFlatten()
    ident = AuthIdentity(principal=principal, email="owner@example.test")
    app.dependency_overrides[current_identity] = lambda: ident
    app.dependency_overrides[require_csrf] = lambda: ident

    client = TestClient(app)

    r1 = client.post(
        f"/api/v1/bots/{bot_id}/runtime/resume",
        json={"reason": "Mở lại", "expected_revision": 1},
    )
    assert r1.status_code == 409
    assert r1.json()["detail"]["code"] == "APPROVAL_REQUIRED"

    r2 = client.post(
        f"/api/v1/bots/{bot_id}/runtime/resume",
        json={"reason": "Mở lại", "expected_revision": 1, "approval_id": str(approval_id)},
    )
    assert r2.status_code == 200
    assert r2.json()["control"]["entry_state"] == "ENABLED"

    r3 = client.post(
        "/api/v1/workspace/runtime/release",
        json={"reason": "Mở lại ws", "expected_revision": 1, "approval_id": str(approval_id)},
    )
    assert r3.status_code == 200
    assert r3.json()["control"]["kill_state"] == "ACTIVE"

    r4 = client.post(
        "/api/v1/workspace/flatten/confirm",
        json={
            "preview_id": str(preview_id),
            "preview_hash": "a" * 64,
            "idempotency_key": "k-1",
            "reason": "Flatten",
        },
    )
    assert r4.status_code == 403
    assert r4.json()["detail"]["code"] == "APPROVAL_CHECKER_REVOKED"
