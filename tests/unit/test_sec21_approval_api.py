"""Unit test cho API inbox và UI phê duyệt SEC-21/Task3."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

from fastapi.testclient import TestClient

from trading_bot.admin.approval_service import ApprovalError, ApprovalRequestSnapshot
from trading_bot.app import create_app
from trading_bot.auth.action_challenge import (
    STEP_UP_CHALLENGE_HEADER,
    STEP_UP_CODE_HEADER,
    ActionChallengeError,
)
from trading_bot.auth.cookies import SESSION_COOKIE_BASE_NAME
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.service import AuthenticationFailure, AuthIdentity
from trading_bot.config.settings import AppSettings
from trading_bot.domain.approvals import ApprovalStatus


@dataclass
class _StubAuthService:
    identity: AuthIdentity | None
    csrf_ok: bool = True

    async def authenticate(self, cookie_value: str | None) -> AuthIdentity:
        if self.identity is None or cookie_value != "valid-session":
            raise AuthenticationFailure(401, "Chưa đăng nhập", code="AUTH_REQUIRED")
        return self.identity

    async def verify_csrf(self, cookie_value: str | None, csrf_token: str | None) -> None:
        if not self.csrf_ok or csrf_token != "valid-csrf":
            raise AuthenticationFailure(403, "CSRF không hợp lệ", code="CSRF_FAILED")

    async def issue_csrf_token(self, cookie_value: str | None) -> str:
        del cookie_value
        return "valid-csrf"


def _make_identity(
    *,
    workspace_id: UUID,
    roles: frozenset[Role],
    user_id: UUID | None = None,
    membership_id: UUID | None = None,
) -> AuthIdentity:
    now = datetime.now(UTC)
    return AuthIdentity(
        principal=Principal(
            user_id=user_id or uuid4(),
            membership_id=membership_id or uuid4(),
            workspace_id=workspace_id,
            roles=roles,
            mfa_verified_at=now,
            mfa_method=MfaMethod.TOTP,
            session_id=uuid4(),
        ),
        email="tester@crypidian.local",
    )


def _make_snapshot(
    *,
    workspace_id: UUID,
    requested_by: UUID,
    requested_by_user_id: UUID,
    status: str = ApprovalStatus.PENDING.value,
    action: str = "settings.publish",
    payload: dict[str, Any] | None = None,
) -> ApprovalRequestSnapshot:
    now = datetime.now(UTC)
    return ApprovalRequestSnapshot(
        id=uuid4(),
        workspace_id=workspace_id,
        action=action,
        environment="PAPER",
        subject_type="workspace_settings_version",
        subject_id=uuid4(),
        subject_version_id=None,
        base_version_id=None,
        expected_revision=2,
        canonical_payload=payload or {"payload": {"api_secret": "raw-secret", "max_leverage": 8}},
        payload_hash="a" * 64,
        schema_version=1,
        required_approvals=1,
        requested_by=requested_by,
        requested_by_user_id=requested_by_user_id,
        decided_by=None,
        decided_by_user_id=None,
        status=status,
        reason="Nâng đòn bẩy",
        decision_reason=None,
        created_at=now,
        decided_at=None,
        expires_at=now + timedelta(hours=24),
        consumed_at=None,
    )


def test_runtime_process_does_not_mount_approval_routes() -> None:
    runtime_app = create_app(
        AppSettings(app_env="test", process_role="trading-runtime", runtime_workspace_id=uuid4())
    )
    client = TestClient(runtime_app)
    assert client.get("/api/v1/approvals").status_code == 404
    assert client.get("/admin/approvals").status_code == 404


def test_auth_csrf_and_schema_reject_unauthenticated_and_raw_payload() -> None:
    app = create_app(AppSettings(app_env="test"))
    ws = uuid4()
    maker = _make_identity(workspace_id=ws, roles=frozenset({Role.STRATEGY_ADMIN}))
    app.state.auth_service = _StubAuthService(identity=maker)
    app.state.approval_service = AsyncMock()
    app.state.session_factory = MagicMock()
    client = TestClient(app)

    # 401 khi thiếu session cookie
    unauth = client.get("/api/v1/approvals")
    assert unauth.status_code == 401

    # 403 khi thiếu CSRF token
    no_csrf = client.post(
        "/api/v1/approvals",
        cookies={SESSION_COOKIE_BASE_NAME: "valid-session"},
        json={
            "action": "settings.publish",
            "subject_type": "workspace_settings_version",
            "subject_id": str(uuid4()),
            "reason": "Test",
        },
    )
    assert no_csrf.status_code == 403

    # 422 khi client cố gửi raw payload (extra="forbid")
    bad_schema = client.post(
        "/api/v1/approvals",
        cookies={SESSION_COOKIE_BASE_NAME: "valid-session"},
        headers={"X-CSRF-Token": "valid-csrf"},
        json={
            "action": "settings.publish",
            "subject_type": "workspace_settings_version",
            "subject_id": str(uuid4()),
            "reason": "Test",
            "payload": {"max_leverage": 100},
        },
    )
    assert bad_schema.status_code == 422


def test_pagination_scope_detail_redaction_and_maker_cannot_self_approve(
    monkeypatch: Any,
) -> None:
    app = create_app(AppSettings(app_env="test"))
    ws = uuid4()
    maker = _make_identity(workspace_id=ws, roles=frozenset({Role.OWNER}))
    other_maker_id = uuid4()
    other_user_id = uuid4()
    app.state.auth_service = _StubAuthService(identity=maker)
    app.state.session_factory = MagicMock()

    snap_own = _make_snapshot(
        workspace_id=ws,
        requested_by=maker.principal.membership_id,
        requested_by_user_id=maker.principal.user_id,
    )
    snap_other = _make_snapshot(
        workspace_id=ws,
        requested_by=other_maker_id,
        requested_by_user_id=other_user_id,
        status=ApprovalStatus.STALE.value,
    )

    async def _fake_list_inbox(*args: Any, **kwargs: Any) -> tuple[list[Any], int]:
        del args, kwargs
        return [snap_own, snap_other], 5

    monkeypatch.setattr("trading_bot.admin.approval_router._list_inbox", _fake_list_inbox)
    client = TestClient(app)
    resp = client.get(
        "/api/v1/approvals?limit=2&offset=0",
        cookies={SESSION_COOKIE_BASE_NAME: "valid-session"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 5
    assert body["has_more"] is True
    assert len(body["items"]) == 2
    assert body["items"][0]["can_decide"] is False  # Maker không tự duyệt
    assert body["items"][0]["can_cancel"] is True
    assert body["items"][1]["status"] == "STALE"

    # Detail redaction & 404 cross-workspace
    class _FakeUnit:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.session = MagicMock()

        async def __aenter__(self) -> _FakeUnit:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

    class _FakeRepo:
        def __init__(self, unit: Any) -> None:
            del unit

        async def get_by_id(self, *, workspace_id: UUID, approval_id: UUID) -> Any:
            if approval_id == snap_own.id and workspace_id == ws:
                return snap_own
            return None

    monkeypatch.setattr("trading_bot.admin.approval_router.UnitOfWork", _FakeUnit)
    monkeypatch.setattr("trading_bot.admin.approval_router.ApprovalRequestRepository", _FakeRepo)

    detail_ok = client.get(
        f"/api/v1/approvals/{snap_own.id}",
        cookies={SESSION_COOKIE_BASE_NAME: "valid-session"},
    )
    assert detail_ok.status_code == 200
    detail_json = detail_ok.json()
    assert detail_json["canonical_payload"]["payload"]["api_secret"] == "[REDACTED]"
    assert detail_json["can_decide"] is False

    not_found = client.get(
        f"/api/v1/approvals/{uuid4()}",
        cookies={SESSION_COOKIE_BASE_NAME: "valid-session"},
    )
    assert not_found.status_code == 404


def test_decision_step_up_headers_403_409_and_cancel() -> None:
    app = create_app(AppSettings(app_env="test"))
    ws = uuid4()
    checker = _make_identity(workspace_id=ws, roles=frozenset({Role.OWNER}))
    app.state.auth_service = _StubAuthService(identity=checker)
    app.state.session_factory = MagicMock()

    snap_approved = _make_snapshot(
        workspace_id=ws,
        requested_by=uuid4(),
        requested_by_user_id=uuid4(),
        status=ApprovalStatus.APPROVED.value,
    )
    approval_svc = AsyncMock()
    approval_svc.decide_request.return_value = snap_approved
    approval_svc.cancel_request.return_value = _make_snapshot(
        workspace_id=ws,
        requested_by=checker.principal.membership_id,
        requested_by_user_id=checker.principal.user_id,
        status=ApprovalStatus.CANCELLED.value,
    )
    app.state.approval_service = approval_svc
    client = TestClient(app)

    challenge_id = uuid4()
    resp = client.post(
        f"/api/v1/approvals/{snap_approved.id}/decision",
        cookies={SESSION_COOKIE_BASE_NAME: "valid-session"},
        headers={
            "X-CSRF-Token": "valid-csrf",
            STEP_UP_CHALLENGE_HEADER: str(challenge_id),
            STEP_UP_CODE_HEADER: "123456",
        },
        json={"decision": "APPROVE", "reason": "Đã kiểm tra kỹ"},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "APPROVED"

    # Challenge invalid -> 403
    approval_svc.decide_request.side_effect = ActionChallengeError(
        403, "STEP_UP_CODE_INVALID", "Sai mã"
    )
    err_403 = client.post(
        f"/api/v1/approvals/{snap_approved.id}/decision",
        cookies={SESSION_COOKIE_BASE_NAME: "valid-session"},
        headers={"X-CSRF-Token": "valid-csrf"},
        json={"decision": "APPROVE", "reason": "Thử", "challenge_id": str(challenge_id)},
    )
    assert err_403.status_code == 403

    # Stale/Expired -> 409
    approval_svc.decide_request.side_effect = ApprovalError(409, "APPROVAL_EXPIRED", "Đã hết hạn")
    err_409 = client.post(
        f"/api/v1/approvals/{snap_approved.id}/decision",
        cookies={SESSION_COOKIE_BASE_NAME: "valid-session"},
        headers={"X-CSRF-Token": "valid-csrf"},
        json={"decision": "APPROVE", "reason": "Thử"},
    )
    assert err_409.status_code == 409

    # Cancel -> 200 CANCELLED
    cancel_ok = client.post(
        f"/api/v1/approvals/{snap_approved.id}/cancel",
        cookies={SESSION_COOKIE_BASE_NAME: "valid-session"},
        headers={"X-CSRF-Token": "valid-csrf"},
        json={"reason": "Không cần nữa"},
    )
    assert cancel_ok.status_code == 200
    assert cancel_ok.json()["status"] == "CANCELLED"
