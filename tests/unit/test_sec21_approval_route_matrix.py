"""Ma trận route và khóa bypass liên module cho SEC-21 (CRY-477)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import get_type_hints

from fastapi.routing import APIRoute

from trading_bot.admin.approval_router import api_router as approval_router
from trading_bot.admin.bot_control_router import (
    ControlEnableRequest,
    ControlResumeRequest,
    FlattenConfirmRequest,
)
from trading_bot.admin.bot_control_router import router as bot_control_router
from trading_bot.admin.bot_grants_router import GrantBotPermissionRequest
from trading_bot.admin.bot_grants_router import router as bot_grants_router
from trading_bot.admin.bots_router import router as bots_router
from trading_bot.admin.members_router import UpdateMemberRoleRequest
from trading_bot.admin.members_router import router as members_router
from trading_bot.admin.settings_router import router as settings_router
from trading_bot.admin.watchlist_router import router as watchlist_router
from trading_bot.auth.policy import MfaMethod, Permission, Principal, Role, authorize
from trading_bot.domain.approvals import (
    ACTION_BOT_CONFIG_PUBLISH,
    ACTION_BOT_CONFIG_ROLLBACK,
    ACTION_BOT_ENABLE,
    ACTION_BOT_GRANT_WRITE,
    ACTION_BOT_RUNTIME_RESUME,
    ACTION_ENVIRONMENT_DEMO_ENABLE,
    ACTION_ENVIRONMENT_LIVE_ENABLE,
    ACTION_MEMBER_ROLE_WRITE,
    ACTION_RISK_APPETITE_SAVE,
    ACTION_SETTINGS_PUBLISH,
    ACTION_SETTINGS_ROLLBACK,
    ACTION_STRATEGY_RELEASE_PUBLISH,
    ACTION_STRATEGY_RELEASE_RETIRE,
    ACTION_WORKSPACE_FLATTEN_CONFIRM,
    ACTION_WORKSPACE_RUNTIME_RELEASE,
    ALLOWED_APPROVAL_ACTIONS,
    ApprovalPolicy,
    RiskClassification,
)


@dataclass(frozen=True, slots=True)
class ApprovalRouteSpec:
    action: str
    writer_permission: Permission
    allowed_checker_roles: frozenset[Role]
    scope: str
    sec20_step_up: bool
    binding_fields: tuple[str, ...]
    route_paths: tuple[str, ...]


SEC21_APPROVAL_ROUTE_MATRIX: tuple[ApprovalRouteSpec, ...] = (
    ApprovalRouteSpec(
        action=ACTION_SETTINGS_PUBLISH,
        writer_permission=Permission.SETTINGS_WRITE,
        allowed_checker_roles=frozenset({Role.OWNER, Role.STRATEGY_ADMIN}),
        scope="workspace",
        sec20_step_up=True,
        binding_fields=("draft_id", "expected_revision", "settings_hash"),
        route_paths=("/api/v1/settings/drafts/{draft_id}/publish",),
    ),
    ApprovalRouteSpec(
        action=ACTION_SETTINGS_ROLLBACK,
        writer_permission=Permission.SETTINGS_WRITE,
        allowed_checker_roles=frozenset({Role.OWNER, Role.STRATEGY_ADMIN}),
        scope="workspace",
        sec20_step_up=True,
        binding_fields=("target_version_id", "expected_revision", "settings_hash"),
        route_paths=("/api/v1/settings/versions/{version}/rollback",),
    ),
    ApprovalRouteSpec(
        action=ACTION_RISK_APPETITE_SAVE,
        writer_permission=Permission.RISK_PROFILE_WRITE,
        allowed_checker_roles=frozenset({Role.OWNER, Role.RISK_ADMIN}),
        scope="workspace",
        sec20_step_up=True,
        binding_fields=("profile_id", "expected_revision", "risk_payload"),
        route_paths=(),
    ),
    ApprovalRouteSpec(
        action=ACTION_BOT_CONFIG_PUBLISH,
        writer_permission=Permission.STRATEGY_WRITE,
        allowed_checker_roles=frozenset({Role.OWNER, Role.STRATEGY_ADMIN}),
        scope="bot",
        sec20_step_up=True,
        binding_fields=("bot_id", "draft_id", "expected_revision"),
        route_paths=("/api/v1/bots/{bot_id}/config-drafts/{draft_id}/publish",),
    ),
    ApprovalRouteSpec(
        action=ACTION_BOT_CONFIG_ROLLBACK,
        writer_permission=Permission.STRATEGY_WRITE,
        allowed_checker_roles=frozenset({Role.OWNER, Role.STRATEGY_ADMIN}),
        scope="bot",
        sec20_step_up=True,
        binding_fields=("bot_id", "target_version_id", "expected_revision"),
        route_paths=("/api/v1/bots/{bot_id}/config-versions/{version}/rollback",),
    ),
    ApprovalRouteSpec(
        action=ACTION_STRATEGY_RELEASE_PUBLISH,
        writer_permission=Permission.RISK_PROFILE_WRITE,
        allowed_checker_roles=frozenset({Role.OWNER, Role.RISK_ADMIN}),
        scope="workspace",
        sec20_step_up=True,
        binding_fields=("release_id", "status"),
        route_paths=(),
    ),
    ApprovalRouteSpec(
        action=ACTION_STRATEGY_RELEASE_RETIRE,
        writer_permission=Permission.RISK_PROFILE_WRITE,
        allowed_checker_roles=frozenset({Role.OWNER, Role.RISK_ADMIN}),
        scope="workspace",
        sec20_step_up=True,
        binding_fields=("release_id", "status"),
        route_paths=(),
    ),
    ApprovalRouteSpec(
        action=ACTION_MEMBER_ROLE_WRITE,
        writer_permission=Permission.MEMBER_WRITE,
        allowed_checker_roles=frozenset({Role.OWNER}),
        scope="workspace",
        sec20_step_up=True,
        binding_fields=("membership_id", "role"),
        route_paths=("/api/v1/members/{membership_id}/role",),
    ),
    ApprovalRouteSpec(
        action=ACTION_BOT_GRANT_WRITE,
        writer_permission=Permission.MEMBER_WRITE,
        allowed_checker_roles=frozenset({Role.OWNER}),
        scope="bot",
        sec20_step_up=True,
        binding_fields=("bot_id", "membership_id", "permission", "permanent", "expires_at"),
        route_paths=("/api/v1/bot-grants",),
    ),
    ApprovalRouteSpec(
        action=ACTION_BOT_ENABLE,
        writer_permission=Permission.RUNTIME_RESUME,
        allowed_checker_roles=frozenset({Role.OWNER, Role.OPERATOR, Role.RISK_ADMIN}),
        scope="bot",
        sec20_step_up=True,
        binding_fields=("bot_id",),
        route_paths=("/api/v1/bots/{bot_id}/enable",),
    ),
    ApprovalRouteSpec(
        action=ACTION_BOT_RUNTIME_RESUME,
        writer_permission=Permission.RUNTIME_RESUME,
        allowed_checker_roles=frozenset({Role.OWNER, Role.OPERATOR, Role.RISK_ADMIN}),
        scope="bot",
        sec20_step_up=True,
        binding_fields=("bot_id", "expected_revision"),
        route_paths=("/api/v1/bots/{bot_id}/runtime/resume",),
    ),
    ApprovalRouteSpec(
        action=ACTION_WORKSPACE_RUNTIME_RELEASE,
        writer_permission=Permission.WORKSPACE_KILL,
        allowed_checker_roles=frozenset({Role.OWNER, Role.RISK_ADMIN}),
        scope="workspace",
        sec20_step_up=True,
        binding_fields=("workspace_id", "expected_revision"),
        route_paths=("/api/v1/workspace/runtime/release",),
    ),
    ApprovalRouteSpec(
        action=ACTION_WORKSPACE_FLATTEN_CONFIRM,
        writer_permission=Permission.WORKSPACE_KILL,
        allowed_checker_roles=frozenset({Role.OWNER, Role.RISK_ADMIN}),
        scope="workspace",
        sec20_step_up=True,
        binding_fields=("preview_id", "preview_hash", "snapshot_hash", "idempotency_key"),
        route_paths=("/api/v1/workspace/flatten/confirm",),
    ),
    ApprovalRouteSpec(
        action=ACTION_ENVIRONMENT_DEMO_ENABLE,
        writer_permission=Permission.WORKSPACE_KILL,
        allowed_checker_roles=frozenset({Role.OWNER, Role.RISK_ADMIN}),
        scope="workspace",
        sec20_step_up=True,
        binding_fields=("workspace_id", "environment"),
        route_paths=(),
    ),
    ApprovalRouteSpec(
        action=ACTION_ENVIRONMENT_LIVE_ENABLE,
        writer_permission=Permission.MEMBER_WRITE,
        allowed_checker_roles=frozenset({Role.OWNER}),
        scope="workspace",
        sec20_step_up=True,
        binding_fields=("workspace_id", "environment"),
        route_paths=(),
    ),
)


def _route_paths(router: object) -> set[str]:
    routes = getattr(router, "routes", [])
    return {r.path for r in routes if isinstance(r, APIRoute)}


def test_sec21_route_matrix_actions_and_checker_capabilities() -> None:
    """Mọi action trong ma trận đều có policy SEC-21, fail-closed UNKNOWN và đúng role checker."""
    from datetime import UTC, datetime
    from uuid import uuid4

    now = datetime.now(UTC)

    def _p(role: Role) -> Principal:
        return Principal(
            user_id=uuid4(),
            membership_id=uuid4(),
            workspace_id=uuid4(),
            roles=frozenset({role}),
            mfa_verified_at=now,
            mfa_method=MfaMethod.TOTP,
            session_id=uuid4(),
        )

    all_paths = (
        _route_paths(settings_router)
        | _route_paths(bots_router)
        | _route_paths(watchlist_router)
        | _route_paths(members_router)
        | _route_paths(bot_grants_router)
        | _route_paths(bot_control_router)
        | _route_paths(approval_router)
    )

    for entry in SEC21_APPROVAL_ROUTE_MATRIX:
        assert entry.action in ALLOWED_APPROVAL_ACTIONS
        policy = ApprovalPolicy.get_action_policy(entry.action)
        assert entry.sec20_step_up is True
        assert entry.binding_fields
        for role in Role:
            expected_allowed = role in entry.allowed_checker_roles
            assert authorize(_p(role), policy.checker_permission) is expected_allowed, (
                f"{entry.action} role={role.value}"
            )
        for path in entry.route_paths:
            assert path in all_paths, f"Missing route {path} for {entry.action}"

    assert ApprovalPolicy.requires_independent_approval(RiskClassification.UNKNOWN) is True
    assert ApprovalPolicy.requires_independent_approval(RiskClassification.INCREASE) is True
    assert ApprovalPolicy.requires_independent_approval(RiskClassification.REDUCTION) is False
    assert ApprovalPolicy.requires_independent_approval(RiskClassification.NEUTRAL) is False


def test_sec21_request_models_expose_approval_id_and_pause_kill_fast_path() -> None:
    """Các request schema mutation rủi ro đều nhận approval_id; pause/kill vẫn là fast path."""
    for model in (
        UpdateMemberRoleRequest,
        GrantBotPermissionRequest,
        ControlResumeRequest,
        ControlEnableRequest,
        FlattenConfirmRequest,
    ):
        assert "approval_id" in model.model_fields, f"{model.__name__} thiếu approval_id"

    control_routes = {r.path: r for r in bot_control_router.routes if isinstance(r, APIRoute)}
    pause_route = control_routes["/api/v1/bots/{bot_id}/runtime/pause"]
    kill_route = control_routes["/api/v1/workspace/runtime/kill"]
    assert "approval_id" not in get_type_hints(pause_route.endpoint)
    assert "approval_id" not in get_type_hints(kill_route.endpoint)
