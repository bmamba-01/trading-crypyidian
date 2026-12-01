"""Unit test cho SEC-21/Task4: settings propose/approve/publish/rollback & risk appetite."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from trading_bot.admin.approval_service import ApprovalRequestSnapshot
from trading_bot.admin.settings_service import SettingsAdminError, SettingsAdminService
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.config.workspace_settings import WorkspaceSettings
from trading_bot.domain.approvals import ApprovalStatus


@dataclass
class _FakeVersion:
    id: UUID
    workspace_id: UUID
    version: int
    revision: int
    status: str
    settings_json: dict[str, Any]
    settings_hash: str
    parent_version_id: UUID | None
    created_by: UUID
    approved_by: UUID | None = None
    published_at: datetime | None = None
    effective_at: datetime | None = None


@dataclass
class _FakeUnit:
    session: Any
    workspace_id: UUID
    actor_membership_id: UUID | None = None
    request_id: UUID | None = None
    audits: list[Any] = field(default_factory=list)
    outbox: list[Any] = field(default_factory=list)

    async def __aenter__(self) -> _FakeUnit:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    def record_audit(self, **kwargs: Any) -> None:
        self.audits.append(kwargs)

    def enqueue(self, envelope: Any) -> None:
        self.outbox.append(envelope)


def _principal(workspace_id: UUID, roles: frozenset[Role]) -> Principal:
    return Principal(
        user_id=uuid4(),
        membership_id=uuid4(),
        workspace_id=workspace_id,
        roles=roles,
        mfa_verified_at=datetime.now(UTC),
        mfa_method=MfaMethod.TOTP,
        session_id=uuid4(),
    )


def _settings(
    *,
    profile_id: UUID,
    workspace_risk: Decimal = Decimal("0.05"),
    drawdown: Decimal | None = Decimal("0.10"),
) -> WorkspaceSettings:
    return WorkspaceSettings.model_validate(
        {
            "schema_version": 1,
            "runtime": {"mode": "PAPER", "timezone": "UTC"},
            "market_data": {
                "venue": "BINANCE_USDM",
                "symbols": ["BTCUSDT"],
                "timeframes": ["5m", "1h"],
                "max_age_seconds": 30,
            },
            "features": {"formula_version": "features-v1", "sessions_timezone": "UTC"},
            "strategy": {
                "default_release": "h01-v1",
                "parameters": {},
                "entry_timeframe": "5m",
                "confirmation_timeframe": "1h",
            },
            "risk": {
                "profile_version_id": str(profile_id),
                "workspace_max_open_risk_fraction": str(workspace_risk),
                "max_drawdown_fraction": str(drawdown) if drawdown is not None else None,
            },
            "paper_execution": {
                "quote_asset": "USDT",
                "starting_equity": "10000",
                "fee_schedule_version": "fees-v1",
                "fill_model": "next_bar_with_adverse_costs",
            },
        }
    )


def _wire_fake_repo(
    monkeypatch: pytest.MonkeyPatch,
    *,
    ws: UUID,
    versions: list[_FakeVersion],
    profiles: dict[UUID, Any],
) -> None:
    class _FakeRepo:
        def __init__(self, session: Any) -> None:
            del session

        async def lock_workspace(self, workspace_id: UUID) -> None:
            del workspace_id

        async def lock_workspace_risk(self, workspace_id: UUID) -> None:
            del workspace_id

        async def list_versions(self, *, workspace_id: UUID) -> list[_FakeVersion]:
            assert workspace_id == ws
            return list(versions)

        async def get_effective(self, *, workspace_id: UUID) -> _FakeVersion | None:
            assert workspace_id == ws
            published = [v for v in versions if v.status == "PUBLISHED"]
            return published[-1] if published else None

        async def create_draft(
            self,
            *,
            workspace_id: UUID,
            settings: WorkspaceSettings,
            created_by: UUID,
            parent_version_id: UUID | None,
        ) -> _FakeVersion:
            created = _FakeVersion(
                id=uuid4(),
                workspace_id=workspace_id,
                version=len(versions) + 1,
                revision=1,
                status="DRAFT",
                settings_json=settings.model_dump(mode="json"),
                settings_hash="h" * 64,
                parent_version_id=parent_version_id,
                created_by=created_by,
            )
            versions.append(created)
            return created

        async def publish_draft(
            self,
            *,
            workspace_id: UUID,
            draft_id: UUID,
            expected_revision: int,
            approved_by: UUID,
            expected_parent_version_id: UUID | None,
        ) -> _FakeVersion:
            del workspace_id, expected_parent_version_id
            for v in versions:
                if v.id == draft_id:
                    if v.revision != expected_revision:
                        raise AssertionError("revision mismatch")
                    v.status = "PUBLISHED"
                    v.approved_by = approved_by
                    v.effective_at = datetime.now(UTC)
                    return v
            raise AssertionError("draft not found")

    monkeypatch.setattr("trading_bot.admin.settings_service.WorkspaceSettingsRepository", _FakeRepo)

    class _FakeSession:
        async def scalar(self, stmt: Any) -> Any:
            del stmt
            return next(iter(profiles.values()), None)

    monkeypatch.setattr(
        "trading_bot.admin.settings_service.UnitOfWork",
        lambda sessions, **kw: _FakeUnit(session=_FakeSession(), **kw),
    )
    monkeypatch.setattr(
        "trading_bot.admin.settings_service.SettingsAdminService._guard_paper_policy_change",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "trading_bot.admin.settings_service.SettingsAdminService._record_capacity",
        AsyncMock(return_value={"status": "OK"}),
    )
    monkeypatch.setattr(
        "trading_bot.admin.settings_service.risk_limits_from_profile",
        lambda prof: SimpleNamespace(limits=prof),
    )


@pytest.mark.asyncio
async def test_draft_bypass_blocked_on_risk_increase_and_unknown_allowed_with_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = uuid4()
    maker = _principal(ws, frozenset({Role.OWNER}))
    checker = _principal(ws, frozenset({Role.RISK_ADMIN}))
    profile_id = uuid4()

    v1 = _FakeVersion(
        id=uuid4(),
        workspace_id=ws,
        version=1,
        revision=1,
        status="PUBLISHED",
        settings_json=_settings(profile_id=profile_id, workspace_risk=Decimal("0.05")).model_dump(
            mode="json"
        ),
        settings_hash="h1",
        parent_version_id=None,
        created_by=maker.membership_id,
        approved_by=checker.membership_id,
    )
    v2_draft = _FakeVersion(
        id=uuid4(),
        workspace_id=ws,
        version=2,
        revision=1,
        status="DRAFT",
        settings_json=_settings(profile_id=profile_id, workspace_risk=Decimal("0.10")).model_dump(
            mode="json"
        ),
        settings_hash="h2",
        parent_version_id=v1.id,
        created_by=maker.membership_id,
    )
    profiles = {
        profile_id: SimpleNamespace(
            per_trade_risk_fraction=Decimal("0.01"),
            account_max_open_risk_fraction=Decimal("0.05"),
            max_positions=3,
            max_leverage=Decimal("5"),
            max_notional=Decimal("1000"),
            max_symbol_notional=Decimal("500"),
            max_aggregate_open_risk=Decimal("100"),
            max_concentration_fraction=Decimal("0.5"),
        )
    }
    _wire_fake_repo(monkeypatch, ws=ws, versions=[v1, v2_draft], profiles=profiles)

    approval_svc = AsyncMock()
    approval_id = uuid4()
    approval_svc.consume_request.return_value = ApprovalRequestSnapshot(
        id=approval_id,
        workspace_id=ws,
        action="settings.publish",
        environment="PAPER",
        subject_type="workspace_settings_version",
        subject_id=v2_draft.id,
        subject_version_id=v2_draft.id,
        base_version_id=v1.id,
        expected_revision=1,
        canonical_payload={},
        payload_hash="x" * 64,
        schema_version=1,
        required_approvals=1,
        requested_by=maker.membership_id,
        requested_by_user_id=maker.user_id,
        decided_by=checker.membership_id,
        decided_by_user_id=checker.user_id,
        status=ApprovalStatus.CONSUMED.value,
        reason="tăng risk",
        decision_reason="ok",
        created_at=datetime.now(UTC),
        decided_at=datetime.now(UTC),
        expires_at=None,
        consumed_at=datetime.now(UTC),
    )

    service = SettingsAdminService(object(), approval_service=approval_svc)  # type: ignore[arg-type]

    # 1. DRAFT bypass không có approval_id -> 409 APPROVAL_REQUIRED
    with pytest.raises(SettingsAdminError) as err:
        await service.publish_draft(maker, draft_id=v2_draft.id, expected_revision=1)
    assert err.value.status_code == 409
    assert err.value.code == "APPROVAL_REQUIRED"

    # 2. Có approval_id đã duyệt -> consume và ghi approved_by là checker
    published = await service.publish_draft(
        maker, draft_id=v2_draft.id, expected_revision=1, approval_id=approval_id
    )
    assert published["status"] == "PUBLISHED"
    assert v2_draft.approved_by == checker.membership_id
    approval_svc.consume_request.assert_awaited_once()


@pytest.mark.asyncio
async def test_risk_reduction_and_neutral_fast_path_succeed_without_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = uuid4()
    maker = _principal(ws, frozenset({Role.OWNER}))
    profile_id = uuid4()

    v1 = _FakeVersion(
        id=uuid4(),
        workspace_id=ws,
        version=1,
        revision=1,
        status="PUBLISHED",
        settings_json=_settings(profile_id=profile_id, workspace_risk=Decimal("0.08")).model_dump(
            mode="json"
        ),
        settings_hash="h1",
        parent_version_id=None,
        created_by=maker.membership_id,
    )
    v2_reduce = _FakeVersion(
        id=uuid4(),
        workspace_id=ws,
        version=2,
        revision=1,
        status="DRAFT",
        settings_json=_settings(profile_id=profile_id, workspace_risk=Decimal("0.03")).model_dump(
            mode="json"
        ),
        settings_hash="h2",
        parent_version_id=v1.id,
        created_by=maker.membership_id,
    )
    profiles = {
        profile_id: SimpleNamespace(
            per_trade_risk_fraction=Decimal("0.01"),
            account_max_open_risk_fraction=Decimal("0.05"),
            max_positions=3,
            max_leverage=Decimal("5"),
            max_notional=Decimal("1000"),
            max_symbol_notional=Decimal("500"),
            max_aggregate_open_risk=Decimal("100"),
            max_concentration_fraction=Decimal("0.5"),
        )
    }
    _wire_fake_repo(monkeypatch, ws=ws, versions=[v1, v2_reduce], profiles=profiles)

    service = SettingsAdminService(object())  # type: ignore[arg-type]
    published = await service.publish_draft(maker, draft_id=v2_reduce.id, expected_revision=1)
    assert published["status"] == "PUBLISHED"
    assert v2_reduce.approved_by == maker.membership_id


@pytest.mark.asyncio
async def test_rollback_increasing_risk_requires_independent_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = uuid4()
    maker = _principal(ws, frozenset({Role.OWNER}))
    profile_id = uuid4()

    v1_high = _FakeVersion(
        id=uuid4(),
        workspace_id=ws,
        version=1,
        revision=1,
        status="PUBLISHED",
        settings_json=_settings(profile_id=profile_id, workspace_risk=Decimal("0.10")).model_dump(
            mode="json"
        ),
        settings_hash="h1",
        parent_version_id=None,
        created_by=maker.membership_id,
    )
    v2_low = _FakeVersion(
        id=uuid4(),
        workspace_id=ws,
        version=2,
        revision=1,
        status="PUBLISHED",
        settings_json=_settings(profile_id=profile_id, workspace_risk=Decimal("0.02")).model_dump(
            mode="json"
        ),
        settings_hash="h2",
        parent_version_id=v1_high.id,
        created_by=maker.membership_id,
    )
    profiles = {
        profile_id: SimpleNamespace(
            per_trade_risk_fraction=Decimal("0.01"),
            account_max_open_risk_fraction=Decimal("0.05"),
            max_positions=3,
            max_leverage=Decimal("5"),
            max_notional=Decimal("1000"),
            max_symbol_notional=Decimal("500"),
            max_aggregate_open_risk=Decimal("100"),
            max_concentration_fraction=Decimal("0.5"),
        )
    }
    _wire_fake_repo(monkeypatch, ws=ws, versions=[v1_high, v2_low], profiles=profiles)

    service = SettingsAdminService(object())  # type: ignore[arg-type]
    with pytest.raises(SettingsAdminError) as err:
        await service.rollback(maker, version=1, reason="Quay lại bản risk cao hơn")
    assert err.value.status_code == 409
    assert err.value.code == "APPROVAL_REQUIRED"
