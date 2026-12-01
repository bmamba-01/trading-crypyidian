"""Unit test cho domain approval SEC-21 (classifier, canonical hash, state machine, policy)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from trading_bot.auth.policy import Permission
from trading_bot.domain.approvals import (
    LEGACY_UNBOUND_HASH,
    ApprovalActionPolicy,
    ApprovalPolicy,
    ApprovalStatus,
    ApprovalTransitionError,
    RiskClassification,
    canonical_approval_payload,
    hash_approval_payload,
    redact_sensitive_fields,
    validate_status_transition,
)


def test_canonical_payload_and_hash_are_deterministic_and_normalize_types() -> None:
    uid = uuid4()
    dt = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    payload_a = {
        "b": Decimal("10.5000"),
        "a": uid,
        "ts": dt,
        "nested": {"y": 2, "x": 1},
    }
    payload_b = {
        "nested": {"x": 1, "y": 2},
        "ts": dt.isoformat(),
        "a": str(uid),
        "b": Decimal("10.5"),
    }

    assert canonical_approval_payload(payload_a) == canonical_approval_payload(payload_b)
    assert hash_approval_payload(payload_a) == hash_approval_payload(payload_b)
    assert len(hash_approval_payload(payload_a)) == 64


def test_redact_sensitive_fields_masks_secrets_recursively() -> None:
    raw = {
        "api_key": "live-key-123",
        "nested": {"secret_token": "tok", "max_leverage": 5},
        "items": [{"password": "pw", "symbol": "BTCUSDT"}],
    }
    redacted = redact_sensitive_fields(raw)
    assert redacted["api_key"] == "[REDACTED]"
    assert redacted["nested"]["secret_token"] == "[REDACTED]"
    assert redacted["nested"]["max_leverage"] == 5
    assert redacted["items"][0]["password"] == "[REDACTED]"
    assert redacted["items"][0]["symbol"] == "BTCUSDT"


def test_approval_policy_allowlist_and_checker_capability() -> None:
    assert ApprovalPolicy.is_allowed_action("settings.publish")
    assert ApprovalPolicy.checker_capability("settings.publish") == Permission.SETTINGS_WRITE.value
    assert (
        ApprovalPolicy.checker_capability("risk_appetite.save")
        == Permission.RISK_PROFILE_WRITE.value
    )
    assert (
        ApprovalPolicy.checker_capability("workspace.flatten.confirm")
        == Permission.WORKSPACE_KILL.value
    )
    assert ApprovalPolicy.checker_capability("member.role.write") == Permission.MEMBER_WRITE.value

    with pytest.raises(ValueError, match="allowlist"):
        ApprovalPolicy.checker_capability("unknown.unregistered.action")


def test_approval_policy_expiry_ttl_short_for_runtime_actions_and_24h_for_config() -> None:
    assert ApprovalPolicy.expiry_ttl("settings.publish", "PAPER") == timedelta(hours=24)
    assert ApprovalPolicy.expiry_ttl("workspace.runtime.release", "LIVE") == timedelta(minutes=5)
    assert ApprovalPolicy.expiry_ttl("workspace.flatten.confirm", "LIVE") == timedelta(minutes=5)
    assert ApprovalPolicy.expiry_ttl("bot.runtime.resume", "PAPER") == timedelta(minutes=5)


def test_classify_change_settings_and_risk_appetite_fail_closed() -> None:
    before = {
        "max_leverage": Decimal("5"),
        "max_risk_per_trade": Decimal("0.01"),
        "daily_loss_limit": Decimal("0.03"),
        "max_open_positions": 3,
        "live_enabled": False,
    }
    after_increase = {**before, "max_leverage": Decimal("10")}
    after_reduction = {**before, "max_leverage": Decimal("3")}
    after_neutral = dict(before)

    assert (
        ApprovalPolicy.classify_change("settings.publish", before, after_increase, "PAPER")
        is RiskClassification.INCREASE
    )
    assert (
        ApprovalPolicy.classify_change("settings.publish", before, after_reduction, "PAPER")
        is RiskClassification.REDUCTION
    )
    assert (
        ApprovalPolicy.classify_change("settings.publish", before, after_neutral, "PAPER")
        is RiskClassification.NEUTRAL
    )
    # Missing baseline -> UNKNOWN (fail-closed, requires checker)
    assert (
        ApprovalPolicy.classify_change("settings.publish", None, after_reduction, "PAPER")
        is RiskClassification.UNKNOWN
    )
    # Unknown action -> UNKNOWN
    assert (
        ApprovalPolicy.classify_change("weird.action", before, after_reduction, "PAPER")
        is RiskClassification.UNKNOWN
    )
    # LIVE strategy/grant/flatten actions always require independent approval
    assert (
        ApprovalPolicy.classify_change(
            "workspace.flatten.confirm", {"armed": True}, {"armed": True}, "LIVE"
        )
        is RiskClassification.INCREASE
    )
    assert ApprovalPolicy.requires_independent_approval(RiskClassification.INCREASE) is True
    assert ApprovalPolicy.requires_independent_approval(RiskClassification.UNKNOWN) is True
    assert ApprovalPolicy.requires_independent_approval(RiskClassification.REDUCTION) is False
    assert ApprovalPolicy.requires_independent_approval(RiskClassification.NEUTRAL) is False


def test_state_machine_transitions_and_terminal_states() -> None:
    validate_status_transition(ApprovalStatus.PENDING, ApprovalStatus.APPROVED)
    validate_status_transition(ApprovalStatus.PENDING, ApprovalStatus.REJECTED)
    validate_status_transition(ApprovalStatus.PENDING, ApprovalStatus.STALE)
    validate_status_transition(ApprovalStatus.PENDING, ApprovalStatus.EXPIRED)
    validate_status_transition(ApprovalStatus.PENDING, ApprovalStatus.CANCELLED)
    validate_status_transition(ApprovalStatus.APPROVED, ApprovalStatus.CONSUMED)
    validate_status_transition(ApprovalStatus.APPROVED, ApprovalStatus.STALE)
    validate_status_transition(ApprovalStatus.APPROVED, ApprovalStatus.EXPIRED)
    validate_status_transition(ApprovalStatus.APPROVED, ApprovalStatus.CANCELLED)

    # Disallowed bypasses
    with pytest.raises(ApprovalTransitionError):
        validate_status_transition(ApprovalStatus.PENDING, ApprovalStatus.CONSUMED)
    with pytest.raises(ApprovalTransitionError):
        validate_status_transition(ApprovalStatus.REJECTED, ApprovalStatus.APPROVED)
    with pytest.raises(ApprovalTransitionError):
        validate_status_transition(ApprovalStatus.CONSUMED, ApprovalStatus.STALE)
    with pytest.raises(ApprovalTransitionError):
        validate_status_transition(ApprovalStatus.STALE, ApprovalStatus.APPROVED)


def test_policy_exposes_single_admin_paper_disabled() -> None:
    policy: ApprovalActionPolicy = ApprovalPolicy.get_action_policy("settings.publish")
    assert policy.required_approvals == 1
    assert LEGACY_UNBOUND_HASH == "LEGACY_UNBOUND"
