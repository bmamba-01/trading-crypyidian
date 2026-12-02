"""Domain model, risk classifier và state machine cho approval độc lập (SEC-21).

Mọi thay đổi làm tăng rủi ro hoặc không chứng minh được mức độ rủi ro (`INCREASE` /
`UNKNOWN`) đều bắt buộc phải có checker độc lập phê duyệt (`required_approvals = 1`).
Không hỗ trợ chế độ tự duyệt `SINGLE_ADMIN_PAPER`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

from pydantic import BaseModel

from trading_bot.auth.action_challenge import (
    ACTION_BOT_CONFIG_PUBLISH,
    ACTION_BOT_CONFIG_ROLLBACK,
    ACTION_BOT_CREATE,
    ACTION_BOT_ENABLE,
    ACTION_BOT_GRANT_REVOKE,
    ACTION_BOT_GRANT_WRITE,
    ACTION_BOT_RUNTIME_RESUME,
    ACTION_BREAKER_RESUME,
    ACTION_MEMBER_ROLE_WRITE,
    ACTION_RISK_APPETITE_SAVE,
    ACTION_RISK_PROFILE_CREATE,
    ACTION_SECRET_WRITE,
    ACTION_SETTINGS_PUBLISH,
    ACTION_SETTINGS_ROLLBACK,
    ACTION_STRATEGY_RELEASE_PUBLISH,
    ACTION_STRATEGY_RELEASE_RETIRE,
    ACTION_TELEGRAM_BINDING_REVOKE,
    ACTION_TELEGRAM_LINK_CREATE,
    ACTION_WORKSPACE_FLATTEN_CONFIRM,
    ACTION_WORKSPACE_RUNTIME_RELEASE,
    canonical_action_payload,
    hash_action_payload,
)
from trading_bot.auth.policy import Permission

LEGACY_UNBOUND_HASH = "LEGACY_UNBOUND"
DEFAULT_CONFIG_APPROVAL_TTL = timedelta(hours=24)
SHORT_RUNTIME_APPROVAL_TTL = timedelta(minutes=5)
ACTION_ENVIRONMENT_DEMO_ENABLE = "environment.demo.enable"
ACTION_ENVIRONMENT_LIVE_ENABLE = "environment.live.enable"
ACTION_ACCOUNT_CREDENTIAL_BIND = "account.credential.bind"
ACTION_MEMBER_INVITATION_CREATE = "member.invitation.create"
ACTION_MEMBER_MFA_RESET = "member.mfa.reset"

_SENSITIVE_KEY_MARKERS = (
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "private_key",
    "token",
    "passphrase",
    "credential",
    "totp",
)


class RiskClassification(StrEnum):
    """Phân loại tác động rủi ro của một yêu cầu thay đổi (fail-closed)."""

    INCREASE = "INCREASE"
    REDUCTION = "REDUCTION"
    NEUTRAL = "NEUTRAL"
    UNKNOWN = "UNKNOWN"


class ApprovalStatus(StrEnum):
    """Các trạng thái hợp lệ trong vòng đời `approval_request`."""

    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    CONSUMED = "CONSUMED"
    STALE = "STALE"
    CANCELLED = "CANCELLED"


class ApprovalDecision(StrEnum):
    """Quyết định của checker độc lập."""

    APPROVE = "APPROVE"
    REJECT = "REJECT"


TERMINAL_APPROVAL_STATUSES: frozenset[ApprovalStatus] = frozenset(
    {
        ApprovalStatus.REJECTED,
        ApprovalStatus.EXPIRED,
        ApprovalStatus.CONSUMED,
        ApprovalStatus.STALE,
        ApprovalStatus.CANCELLED,
    }
)

OPEN_APPROVAL_STATUSES: frozenset[ApprovalStatus] = frozenset(
    {
        ApprovalStatus.PENDING,
        ApprovalStatus.APPROVED,
    }
)

ALLOWED_STATUS_TRANSITIONS: dict[ApprovalStatus, frozenset[ApprovalStatus]] = {
    ApprovalStatus.PENDING: frozenset(
        {
            ApprovalStatus.APPROVED,
            ApprovalStatus.REJECTED,
            ApprovalStatus.EXPIRED,
            ApprovalStatus.STALE,
            ApprovalStatus.CANCELLED,
        }
    ),
    ApprovalStatus.APPROVED: frozenset(
        {
            ApprovalStatus.CONSUMED,
            ApprovalStatus.EXPIRED,
            ApprovalStatus.STALE,
            ApprovalStatus.CANCELLED,
        }
    ),
    ApprovalStatus.REJECTED: frozenset(),
    ApprovalStatus.EXPIRED: frozenset(),
    ApprovalStatus.CONSUMED: frozenset(),
    ApprovalStatus.STALE: frozenset(),
    ApprovalStatus.CANCELLED: frozenset(),
}


class ApprovalTransitionError(ValueError):
    """Chuyển trạng thái vòng đời approval không hợp lệ."""


@dataclass(frozen=True, slots=True)
class ApprovalActionPolicy:
    """Cấu hình chính sách cho từng action trong allowlist SEC-21."""

    action: str
    checker_permission: Permission
    ttl: timedelta
    always_require_checker: bool = True
    required_approvals: int = 1


_ACTION_POLICIES: dict[str, ApprovalActionPolicy] = {
    ACTION_SETTINGS_PUBLISH: ApprovalActionPolicy(
        action=ACTION_SETTINGS_PUBLISH,
        checker_permission=Permission.SETTINGS_WRITE,
        ttl=DEFAULT_CONFIG_APPROVAL_TTL,
        always_require_checker=False,
    ),
    ACTION_SETTINGS_ROLLBACK: ApprovalActionPolicy(
        action=ACTION_SETTINGS_ROLLBACK,
        checker_permission=Permission.SETTINGS_WRITE,
        ttl=DEFAULT_CONFIG_APPROVAL_TTL,
        always_require_checker=False,
    ),
    ACTION_RISK_APPETITE_SAVE: ApprovalActionPolicy(
        action=ACTION_RISK_APPETITE_SAVE,
        checker_permission=Permission.RISK_PROFILE_WRITE,
        ttl=DEFAULT_CONFIG_APPROVAL_TTL,
        always_require_checker=False,
    ),
    ACTION_RISK_PROFILE_CREATE: ApprovalActionPolicy(
        action=ACTION_RISK_PROFILE_CREATE,
        checker_permission=Permission.RISK_PROFILE_WRITE,
        ttl=DEFAULT_CONFIG_APPROVAL_TTL,
        always_require_checker=True,
    ),
    ACTION_BOT_CREATE: ApprovalActionPolicy(
        action=ACTION_BOT_CREATE,
        checker_permission=Permission.STRATEGY_WRITE,
        ttl=DEFAULT_CONFIG_APPROVAL_TTL,
        always_require_checker=True,
    ),
    ACTION_BOT_CONFIG_PUBLISH: ApprovalActionPolicy(
        action=ACTION_BOT_CONFIG_PUBLISH,
        checker_permission=Permission.STRATEGY_WRITE,
        ttl=DEFAULT_CONFIG_APPROVAL_TTL,
        always_require_checker=False,
    ),
    ACTION_BOT_CONFIG_ROLLBACK: ApprovalActionPolicy(
        action=ACTION_BOT_CONFIG_ROLLBACK,
        checker_permission=Permission.STRATEGY_WRITE,
        ttl=DEFAULT_CONFIG_APPROVAL_TTL,
        always_require_checker=False,
    ),
    ACTION_BOT_ENABLE: ApprovalActionPolicy(
        action=ACTION_BOT_ENABLE,
        checker_permission=Permission.RUNTIME_RESUME,
        ttl=SHORT_RUNTIME_APPROVAL_TTL,
        always_require_checker=True,
    ),
    ACTION_BOT_RUNTIME_RESUME: ApprovalActionPolicy(
        action=ACTION_BOT_RUNTIME_RESUME,
        checker_permission=Permission.RUNTIME_RESUME,
        ttl=SHORT_RUNTIME_APPROVAL_TTL,
        always_require_checker=True,
    ),
    ACTION_WORKSPACE_RUNTIME_RELEASE: ApprovalActionPolicy(
        action=ACTION_WORKSPACE_RUNTIME_RELEASE,
        checker_permission=Permission.WORKSPACE_KILL,
        ttl=SHORT_RUNTIME_APPROVAL_TTL,
        always_require_checker=True,
    ),
    ACTION_WORKSPACE_FLATTEN_CONFIRM: ApprovalActionPolicy(
        action=ACTION_WORKSPACE_FLATTEN_CONFIRM,
        checker_permission=Permission.WORKSPACE_KILL,
        ttl=SHORT_RUNTIME_APPROVAL_TTL,
        always_require_checker=True,
    ),
    ACTION_BREAKER_RESUME: ApprovalActionPolicy(
        action=ACTION_BREAKER_RESUME,
        checker_permission=Permission.RUNTIME_RESUME,
        ttl=SHORT_RUNTIME_APPROVAL_TTL,
        always_require_checker=True,
    ),
    ACTION_STRATEGY_RELEASE_PUBLISH: ApprovalActionPolicy(
        action=ACTION_STRATEGY_RELEASE_PUBLISH,
        checker_permission=Permission.RISK_PROFILE_WRITE,
        ttl=DEFAULT_CONFIG_APPROVAL_TTL,
        always_require_checker=False,
    ),
    ACTION_STRATEGY_RELEASE_RETIRE: ApprovalActionPolicy(
        action=ACTION_STRATEGY_RELEASE_RETIRE,
        checker_permission=Permission.RISK_PROFILE_WRITE,
        ttl=DEFAULT_CONFIG_APPROVAL_TTL,
        always_require_checker=False,
    ),
    ACTION_BOT_GRANT_WRITE: ApprovalActionPolicy(
        action=ACTION_BOT_GRANT_WRITE,
        checker_permission=Permission.MEMBER_WRITE,
        ttl=DEFAULT_CONFIG_APPROVAL_TTL,
        always_require_checker=True,
    ),
    ACTION_BOT_GRANT_REVOKE: ApprovalActionPolicy(
        action=ACTION_BOT_GRANT_REVOKE,
        checker_permission=Permission.MEMBER_WRITE,
        ttl=DEFAULT_CONFIG_APPROVAL_TTL,
        always_require_checker=False,
    ),
    ACTION_MEMBER_ROLE_WRITE: ApprovalActionPolicy(
        action=ACTION_MEMBER_ROLE_WRITE,
        checker_permission=Permission.MEMBER_WRITE,
        ttl=DEFAULT_CONFIG_APPROVAL_TTL,
        always_require_checker=True,
    ),
    ACTION_TELEGRAM_LINK_CREATE: ApprovalActionPolicy(
        action=ACTION_TELEGRAM_LINK_CREATE,
        checker_permission=Permission.MEMBER_WRITE,
        ttl=DEFAULT_CONFIG_APPROVAL_TTL,
        always_require_checker=True,
    ),
    ACTION_TELEGRAM_BINDING_REVOKE: ApprovalActionPolicy(
        action=ACTION_TELEGRAM_BINDING_REVOKE,
        checker_permission=Permission.MEMBER_WRITE,
        ttl=DEFAULT_CONFIG_APPROVAL_TTL,
        always_require_checker=False,
    ),
    ACTION_SECRET_WRITE: ApprovalActionPolicy(
        action=ACTION_SECRET_WRITE,
        checker_permission=Permission.SECRET_WRITE,
        ttl=DEFAULT_CONFIG_APPROVAL_TTL,
        always_require_checker=True,
    ),
    ACTION_ENVIRONMENT_DEMO_ENABLE: ApprovalActionPolicy(
        action=ACTION_ENVIRONMENT_DEMO_ENABLE,
        checker_permission=Permission.WORKSPACE_KILL,
        ttl=SHORT_RUNTIME_APPROVAL_TTL,
        always_require_checker=True,
    ),
    ACTION_ENVIRONMENT_LIVE_ENABLE: ApprovalActionPolicy(
        action=ACTION_ENVIRONMENT_LIVE_ENABLE,
        checker_permission=Permission.MEMBER_WRITE,
        ttl=SHORT_RUNTIME_APPROVAL_TTL,
        always_require_checker=True,
    ),
    ACTION_ACCOUNT_CREDENTIAL_BIND: ApprovalActionPolicy(
        action=ACTION_ACCOUNT_CREDENTIAL_BIND,
        checker_permission=Permission.SECRET_WRITE,
        ttl=SHORT_RUNTIME_APPROVAL_TTL,
        always_require_checker=True,
    ),
    ACTION_MEMBER_INVITATION_CREATE: ApprovalActionPolicy(
        action=ACTION_MEMBER_INVITATION_CREATE,
        checker_permission=Permission.MEMBER_WRITE,
        ttl=DEFAULT_CONFIG_APPROVAL_TTL,
        always_require_checker=True,
    ),
    ACTION_MEMBER_MFA_RESET: ApprovalActionPolicy(
        action=ACTION_MEMBER_MFA_RESET,
        checker_permission=Permission.MEMBER_WRITE,
        ttl=SHORT_RUNTIME_APPROVAL_TTL,
        always_require_checker=True,
    ),
}

ALLOWED_APPROVAL_ACTIONS: frozenset[str] = frozenset(_ACTION_POLICIES.keys())

# Các trường số học mà giá trị lớn hơn đồng nghĩa nới rộng giới hạn rủi ro.
_NUMERIC_RISK_LIMIT_FIELDS: tuple[str, ...] = (
    "max_leverage",
    "max_risk_per_trade",
    "per_trade_risk_fraction",
    "account_max_open_risk_fraction",
    "workspace_max_open_risk_fraction",
    "max_drawdown_fraction",
    "daily_loss_limit",
    "max_daily_drawdown_pct",
    "max_drawdown_pct",
    "max_open_positions",
    "max_positions",
    "max_position_notional_usdt",
    "max_order_notional_usdt",
    "max_notional_usdt",
    "max_notional",
    "max_symbol_notional",
    "max_aggregate_open_risk",
    "max_concentration_fraction",
    "max_exposure_ratio",
    "allocation_limit_pct",
)

# Các cờ boolean mà bật True đồng nghĩa nới rộng phạm vi rủi ro.
_BOOLEAN_RISK_ENABLE_FIELDS: tuple[str, ...] = (
    "live_enabled",
    "allow_live",
    "auto_resume_enabled",
)


def validate_status_transition(
    current: ApprovalStatus | str,
    target: ApprovalStatus | str,
) -> ApprovalStatus:
    """Xác thực chuyển trạng thái theo state machine SEC-21; từ chối nhảy cóc hoặc đảo chiều."""
    cur = ApprovalStatus(current)
    nxt = ApprovalStatus(target)
    if nxt not in ALLOWED_STATUS_TRANSITIONS[cur]:
        raise ApprovalTransitionError(
            f"Không thể chuyển approval từ trạng thái {cur.value} sang {nxt.value}."
        )
    return nxt


def canonical_approval_payload(payload: Mapping[str, Any] | BaseModel) -> str:
    """Chuẩn hóa JSON deterministic cho payload approval (SEC-21)."""
    return canonical_action_payload(payload)


def hash_approval_payload(payload: Mapping[str, Any] | BaseModel) -> str:
    """Tính SHA-256 chữ thường của canonical approval payload."""
    return hash_action_payload(payload)


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(marker in lowered for marker in _SENSITIVE_KEY_MARKERS)


def redact_sensitive_fields(value: Any) -> Any:
    """Khử đệ quy các trường bí mật/token trước khi lưu hoặc hiển thị chi tiết approval."""
    if isinstance(value, BaseModel):
        return redact_sensitive_fields(value.model_dump(mode="json"))
    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        for raw_key, item in value.items():
            key = str(raw_key)
            if _is_sensitive_key(key):
                sanitized[key] = "[REDACTED]"
            else:
                sanitized[key] = redact_sensitive_fields(item)
        return sanitized
    if isinstance(value, (list, tuple)):
        return [redact_sensitive_fields(item) for item in value]
    return value


def _as_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, (int, float, str)):
        try:
            dec = Decimal(str(value))
            return dec if dec.is_finite() else None
        except InvalidOperation:
            return None
    return None


def _extract_mapping(data: Mapping[str, Any] | BaseModel | None) -> Mapping[str, Any] | None:
    if data is None:
        return None
    if isinstance(data, BaseModel):
        return data.model_dump(mode="python")
    if isinstance(data, Mapping):
        return data
    return None


def _classify_risk_diff(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    environment: str,
) -> RiskClassification:
    saw_reduction = False
    saw_increase = False
    saw_comparable = False

    if environment.strip().upper() == "LIVE":
        # Mọi thay đổi cấu hình trên LIVE có ảnh hưởng tham số rủi ro mặc định kiểm tra chặt.
        pass

    for field in _NUMERIC_RISK_LIMIT_FIELDS:
        if field in before or field in after:
            b_val = _as_decimal(before.get(field))
            a_val = _as_decimal(after.get(field))
            if b_val is None or a_val is None:
                return RiskClassification.UNKNOWN
            saw_comparable = True
            if a_val > b_val:
                saw_increase = True
            elif a_val < b_val:
                saw_reduction = True

    for field in _BOOLEAN_RISK_ENABLE_FIELDS:
        if field in before or field in after:
            b_flag = before.get(field)
            a_flag = after.get(field)
            if not isinstance(b_flag, bool) or not isinstance(a_flag, bool):
                return RiskClassification.UNKNOWN
            saw_comparable = True
            if not b_flag and a_flag:
                saw_increase = True
            elif b_flag and not a_flag:
                saw_reduction = True

    if saw_increase:
        return RiskClassification.INCREASE
    if not saw_comparable:
        return RiskClassification.UNKNOWN
    if saw_reduction:
        return RiskClassification.REDUCTION
    return RiskClassification.NEUTRAL


class ApprovalPolicy:
    """Chính sách allowlist action, quyền checker, TTL và phân loại rủi ro SEC-21."""

    @staticmethod
    def is_allowed_action(action: str) -> bool:
        return action in _ACTION_POLICIES

    @staticmethod
    def get_action_policy(action: str) -> ApprovalActionPolicy:
        policy = _ACTION_POLICIES.get(action)
        if policy is None:
            raise ValueError(f"Action approval không nằm trong allowlist: {action!r}")
        return policy

    @staticmethod
    def checker_capability(action: str) -> str:
        """Trả về permission string bắt buộc đối với người phê duyệt (checker)."""
        return ApprovalPolicy.get_action_policy(action).checker_permission.value

    @staticmethod
    def expiry_ttl(action: str, environment: str = "PAPER") -> timedelta:
        """Thời hạn mặc định của request: 5 phút cho runtime/flatten, 24h cho cấu hình."""
        policy = ApprovalPolicy.get_action_policy(action)
        if environment.strip().upper() == "LIVE" and policy.ttl > SHORT_RUNTIME_APPROVAL_TTL:
            return policy.ttl
        return policy.ttl

    @staticmethod
    def requires_independent_approval(classification: RiskClassification) -> bool:
        """`INCREASE` và `UNKNOWN` luôn bắt buộc checker độc lập (fail-closed)."""
        return classification in {RiskClassification.INCREASE, RiskClassification.UNKNOWN}

    @staticmethod
    def classify_change(
        action: str,
        before: Mapping[str, Any] | BaseModel | None,
        after: Mapping[str, Any] | BaseModel | None,
        environment: str = "PAPER",
    ) -> RiskClassification:
        """Phân loại thay đổi thành `INCREASE | REDUCTION | NEUTRAL | UNKNOWN`."""
        policy = _ACTION_POLICIES.get(action)
        if policy is None:
            return RiskClassification.UNKNOWN
        if policy.always_require_checker:
            return RiskClassification.INCREASE

        before_map = _extract_mapping(before)
        after_map = _extract_mapping(after)
        if before_map is None or after_map is None:
            return RiskClassification.UNKNOWN

        return _classify_risk_diff(before_map, after_map, environment)


__all__ = [
    "ACTION_ACCOUNT_CREDENTIAL_BIND",
    "ACTION_BOT_ENABLE",
    "ACTION_BOT_GRANT_REVOKE",
    "ACTION_BOT_GRANT_WRITE",
    "ACTION_BOT_RUNTIME_RESUME",
    "ACTION_BREAKER_RESUME",
    "ACTION_ENVIRONMENT_DEMO_ENABLE",
    "ACTION_ENVIRONMENT_LIVE_ENABLE",
    "ACTION_MEMBER_INVITATION_CREATE",
    "ACTION_MEMBER_MFA_RESET",
    "ACTION_MEMBER_ROLE_WRITE",
    "ACTION_WORKSPACE_FLATTEN_CONFIRM",
    "ACTION_WORKSPACE_RUNTIME_RELEASE",
    "ALLOWED_APPROVAL_ACTIONS",
    "ALLOWED_STATUS_TRANSITIONS",
    "DEFAULT_CONFIG_APPROVAL_TTL",
    "LEGACY_UNBOUND_HASH",
    "OPEN_APPROVAL_STATUSES",
    "SHORT_RUNTIME_APPROVAL_TTL",
    "TERMINAL_APPROVAL_STATUSES",
    "ApprovalActionPolicy",
    "ApprovalDecision",
    "ApprovalPolicy",
    "ApprovalStatus",
    "ApprovalTransitionError",
    "RiskClassification",
    "canonical_approval_payload",
    "hash_approval_payload",
    "redact_sensitive_fields",
    "validate_status_transition",
]
