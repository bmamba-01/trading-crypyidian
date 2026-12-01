"""Unit test cho SEC-21/Task5: bot overlay & strategy/universe release approval."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from trading_bot.admin import bot_service
from trading_bot.admin.approval_service import ApprovalError, ApprovalRequestSnapshot
from trading_bot.admin.bot_service import BotAdminError, BotConfigAdminService
from trading_bot.admin.strategy_release_service import (
    StrategyReleaseAdminError,
    StrategyReleaseAdminService,
)
from trading_bot.auth.policy import MfaMethod, Permission, Principal, Role, authorize
from trading_bot.config.bot_settings import BotConfigOverlay
from trading_bot.domain.approvals import ApprovalPolicy, ApprovalStatus


def _actor(workspace_id: UUID, roles: frozenset[Role]) -> Principal:
    return Principal(
        user_id=uuid4(),
        membership_id=uuid4(),
        workspace_id=workspace_id,
        roles=roles,
        mfa_verified_at=datetime.now(UTC),
        mfa_method=MfaMethod.TOTP,
        session_id=uuid4(),
    )


def _approval_snapshot(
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
        subject_version_id=subject_id,
        base_version_id=None,
        expected_revision=1,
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


def test_strategy_admin_cannot_approve_or_publish_strategy_release() -> None:
    ws = uuid4()
    strategy_admin = _actor(ws, frozenset({Role.STRATEGY_ADMIN}))
    risk_admin = _actor(ws, frozenset({Role.RISK_ADMIN}))
    owner = _actor(ws, frozenset({Role.OWNER}))

    pub_cap = Permission(ApprovalPolicy.checker_capability("strategy_release.publish"))
    ret_cap = Permission(ApprovalPolicy.checker_capability("strategy_release.retire"))
    assert authorize(strategy_admin, pub_cap) is False
    assert authorize(strategy_admin, ret_cap) is False
    assert authorize(risk_admin, pub_cap) is True
    assert authorize(owner, pub_cap) is True


@pytest.mark.asyncio
async def test_demo_live_strategy_release_always_requires_checker() -> None:
    ws = uuid4()
    owner = _actor(ws, frozenset({Role.OWNER}))
    svc = StrategyReleaseAdminService()

    for env in ("DEMO", "LIVE"):
        with pytest.raises(StrategyReleaseAdminError) as pub_err:
            await svc.publish_release(
                owner,
                release_id="h01-v1",
                reason="Publish lên môi trường thật",
                environment=env,
            )
        assert pub_err.value.status_code == 409
        assert pub_err.value.reason_code == "APPROVAL_REQUIRED"

        with pytest.raises(StrategyReleaseAdminError) as ret_err:
            await svc.retire_release(
                owner,
                release_id="h01-v1",
                reason="Retire trên môi trường thật",
                environment=env,
            )
        assert ret_err.value.status_code == 409
        assert ret_err.value.reason_code == "APPROVAL_REQUIRED"


@pytest.mark.asyncio
async def test_bot_overlay_direct_bypass_demo_live_and_increase_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = uuid4()
    bot_id = uuid4()
    account_id = uuid4()
    maker = _actor(ws, frozenset({Role.OWNER}))
    checker = _actor(ws, frozenset({Role.RISK_ADMIN}))

    tight_overlay = BotConfigOverlay.model_validate(
        {"schema_version": 1, "risk": {"per_trade_risk_fraction": "0.005"}}
    )
    loose_overlay = BotConfigOverlay.model_validate(
        {"schema_version": 1, "risk": {"per_trade_risk_fraction": "0.010"}}
    )

    head_record = SimpleNamespace(
        id=uuid4(),
        workspace_id=ws,
        bot_id=bot_id,
        account_id=account_id,
        version=1,
        revision=1,
        status="PUBLISHED",
        overlay_json=tight_overlay.model_dump(mode="json"),
        overlay_hash="h1",
        parent_version_id=None,
        approved_by=maker.membership_id,
    )
    draft_record = SimpleNamespace(
        id=uuid4(),
        workspace_id=ws,
        bot_id=bot_id,
        account_id=account_id,
        version=2,
        revision=1,
        status="DRAFT",
        overlay_json=loose_overlay.model_dump(mode="json"),
        overlay_hash="h2",
        parent_version_id=head_record.id,
        approved_by=None,
    )

    account_mode = ["PAPER"]

    class _FakeUnit:
        def __init__(self, *_a: object, **_kw: object) -> None:
            self.session = object()
            self.audits: list[Any] = []

        async def __aenter__(self) -> _FakeUnit:
            return self

        async def __aexit__(self, *_a: object) -> None:
            return None

        def record_audit(self, **kwargs: Any) -> None:
            self.audits.append(kwargs)

        def enqueue(self, _env: object) -> None:
            return None

    class _FakeVersions:
        def __init__(self, _session: object) -> None:
            pass

        async def lock_bot(self, **_kw: object) -> None:
            return None

        async def get(self, **_kw: object) -> Any:
            return draft_record

        async def get_head(self, **_kw: object) -> Any:
            return head_record

        async def publish_draft(self, **kwargs: Any) -> Any:
            draft_record.status = "PUBLISHED"
            draft_record.approved_by = kwargs["approved_by"]
            return draft_record

    monkeypatch.setattr(bot_service, "UnitOfWork", _FakeUnit)
    monkeypatch.setattr(bot_service, "BotConfigVersionRepository", _FakeVersions)
    monkeypatch.setattr(BotConfigAdminService, "_require", AsyncMock())
    monkeypatch.setattr(
        BotConfigAdminService,
        "_bot",
        AsyncMock(
            return_value=(
                SimpleNamespace(id=bot_id, trading_account_id=account_id),
                SimpleNamespace(id=account_id, mode=account_mode[0]),
            )
        ),
    )
    monkeypatch.setattr(
        BotConfigAdminService, "_lock_for_publish", AsyncMock(return_value=_FakeVersions(None))
    )
    monkeypatch.setattr(BotConfigAdminService, "_replay", AsyncMock(return_value=None))
    monkeypatch.setattr(BotConfigAdminService, "_remember", AsyncMock())
    monkeypatch.setattr(
        BotConfigAdminService,
        "_root",
        AsyncMock(
            return_value=SimpleNamespace(
                published=SimpleNamespace(settings_version_id=uuid4(), settings_hash="root-h"),
                risk_profile=SimpleNamespace(
                    limits=SimpleNamespace(
                        per_trade_risk_fraction=Decimal("0.01"),
                        max_positions=3,
                        max_leverage=Decimal("5"),
                        max_notional=Decimal("1000"),
                        max_symbol_notional=Decimal("500"),
                        max_aggregate_open_risk=Decimal("100"),
                        max_concentration_fraction=Decimal("0.5"),
                    )
                ),
            )
        ),
    )
    monkeypatch.setattr(bot_service, "_issues", lambda *_a, **_kw: [])
    monkeypatch.setattr(bot_service, "_record_change", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        bot_service,
        "serialize_bot_version",
        lambda v: {"id": str(v.id), "approved_by": str(v.approved_by)},
    )

    approval_svc = AsyncMock()
    snap = _approval_snapshot(
        workspace_id=ws,
        action="bot.config.publish",
        subject_type="bot_config_version",
        subject_id=draft_record.id,
        maker=maker,
        checker=checker,
    )
    approval_svc.consume_request.return_value = snap

    svc = BotConfigAdminService(object(), approval_service=approval_svc)  # type: ignore[arg-type]

    # 1. PAPER increase risk without approval -> 409 APPROVAL_REQUIRED
    with pytest.raises(BotAdminError) as inc_err:
        await svc.publish(maker, bot_id=bot_id, draft_id=draft_record.id, expected_revision=1)
    assert inc_err.value.status_code == 409
    assert inc_err.value.code == "APPROVAL_REQUIRED"

    # 2. Replay / stale approval error propagates cleanly
    approval_svc.consume_request.side_effect = ApprovalError(409, "APPROVAL_STALE", "Stale")
    with pytest.raises(BotAdminError) as stale_err:
        await svc.publish(
            maker,
            bot_id=bot_id,
            draft_id=draft_record.id,
            expected_revision=1,
            approval_id=snap.id,
        )
    assert stale_err.value.status_code == 409
    assert stale_err.value.code == "APPROVAL_STALE"

    # 3. Valid approval -> published with checker's membership_id
    approval_svc.consume_request.side_effect = None
    approval_svc.consume_request.return_value = snap
    pub = await svc.publish(
        maker,
        bot_id=bot_id,
        draft_id=draft_record.id,
        expected_revision=1,
        approval_id=snap.id,
    )
    assert pub["approved_by"] == str(checker.membership_id)
