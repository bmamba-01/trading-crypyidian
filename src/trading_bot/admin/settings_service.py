"""Ca sử dụng quản lý bản nháp và phiên bản cấu hình workspace."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from trading_bot.adapters.database.models import (
    RiskProfileVersion,
    WorkspaceSettingsVersion,
)
from trading_bot.adapters.database.repositories.workspace_settings import (
    SettingsReferenceNotFound,
    SettingsVersionConflict,
    WorkspaceSettingsRepository,
)
from trading_bot.admin.approval_service import (
    ApprovalError,
    ApprovalService,
    ApprovalTarget,
)
from trading_bot.application.operational_alert_outbox import sanitize_alert_text
from trading_bot.application.outbox import UnitOfWork
from trading_bot.application.runtime_risk_profile import (
    RiskProfileRuntimeError,
    risk_limits_from_profile,
)
from trading_bot.application.strategy_catalog import strategy_registry
from trading_bot.application.workspace_risk import (
    assess_risk_capacity,
    load_admin_paper_policy_counts,
)
from trading_bot.auth.action_challenge import (
    ACTION_SETTINGS_PUBLISH,
    ACTION_SETTINGS_ROLLBACK,
    ActionChallengeError,
    ActionChallengeService,
    StepUpProof,
    resolve_step_up_proof,
    settings_publish_payload,
    settings_rollback_payload,
    verify_service_step_up,
)
from trading_bot.auth.bot_policy import WORKSPACE_BOT_ROLES
from trading_bot.auth.policy import Permission, Principal, authorize
from trading_bot.auth.service import RECENT_MFA_LIFETIME
from trading_bot.config.workspace_settings import WorkspaceSettings
from trading_bot.domain.approvals import (
    ApprovalDecision,
    ApprovalPolicy,
    RiskClassification,
)
from trading_bot.domain.events import EventEnvelope
from trading_bot.domain.risk.workspace_budget import CapacityStatus
from trading_bot.domain.strategy.registry import UnknownStrategyReleaseError

_SECRET_KEY = re.compile(r"(?:secret|token|password|credential|api[_-]?key|cookie)", re.I)


class SettingsAdminError(Exception):
    """Lỗi nghiệp vụ có mã HTTP ổn định cho API quản trị."""

    def __init__(self, status_code: int, message: str, *, code: str | None = None) -> None:
        self.status_code = status_code
        self.message = message
        self.code = code
        super().__init__(message)


class SettingsAdminService:
    """Thực hiện thay đổi cấu hình trong cùng transaction với audit và outbox."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        action_challenge_service: ActionChallengeService | None = None,
        require_action_step_up: bool = False,
        approval_service: ApprovalService | None = None,
    ) -> None:
        self._sessions = sessions
        self._action_challenge_service = action_challenge_service
        self._require_action_step_up = require_action_step_up
        self._approval_service = approval_service

    def _resolve_approval_service(self) -> ApprovalService:
        if self._approval_service is not None:
            return self._approval_service
        return ApprovalService(
            self._sessions if callable(self._sessions) else None,
            action_challenge_service=self._action_challenge_service,
            require_step_up=self._require_action_step_up,
        )

    async def _load_profile_risk_dict(
        self,
        session: AsyncSession,
        workspace_id: UUID,
        profile_version_id: UUID,
    ) -> dict[str, Any] | None:
        if not hasattr(session, "scalar"):
            return None
        profile = await session.scalar(
            select(RiskProfileVersion).where(
                RiskProfileVersion.workspace_id == workspace_id,
                RiskProfileVersion.id == profile_version_id,
            )
        )
        if profile is None:
            return None
        try:
            limits = risk_limits_from_profile(profile).limits
        except RiskProfileRuntimeError:
            return None
        return {
            "per_trade_risk_fraction": limits.per_trade_risk_fraction,
            "account_max_open_risk_fraction": limits.account_max_open_risk_fraction,
            "max_positions": limits.max_positions,
            "max_leverage": limits.max_leverage,
            "max_notional": limits.max_notional,
            "max_symbol_notional": limits.max_symbol_notional,
            "max_aggregate_open_risk": limits.max_aggregate_open_risk,
            "max_concentration_fraction": limits.max_concentration_fraction,
        }

    async def _classify_settings_change(
        self,
        session: AsyncSession,
        workspace_id: UUID,
        current_settings: WorkspaceSettings | None,
        next_settings: WorkspaceSettings,
        *,
        action: str = ACTION_SETTINGS_PUBLISH,
        environment: str = "PAPER",
    ) -> RiskClassification:
        if current_settings is None:
            return RiskClassification.NEUTRAL
        if current_settings.risk == next_settings.risk:
            return RiskClassification.NEUTRAL

        before_map: dict[str, Any] = {
            "workspace_max_open_risk_fraction": (
                current_settings.risk.workspace_max_open_risk_fraction
            ),
        }
        after_map: dict[str, Any] = {
            "workspace_max_open_risk_fraction": (
                next_settings.risk.workspace_max_open_risk_fraction
            ),
        }
        if (
            current_settings.risk.max_drawdown_fraction is not None
            or next_settings.risk.max_drawdown_fraction is not None
        ):
            before_map["max_drawdown_fraction"] = (
                current_settings.risk.max_drawdown_fraction
                if current_settings.risk.max_drawdown_fraction is not None
                else Decimal("0.10")
            )
            after_map["max_drawdown_fraction"] = (
                next_settings.risk.max_drawdown_fraction
                if next_settings.risk.max_drawdown_fraction is not None
                else Decimal("0.10")
            )

        if current_settings.risk.profile_version_id != next_settings.risk.profile_version_id:
            before_profile = await self._load_profile_risk_dict(
                session, workspace_id, current_settings.risk.profile_version_id
            )
            after_profile = await self._load_profile_risk_dict(
                session, workspace_id, next_settings.risk.profile_version_id
            )
            if before_profile is None or after_profile is None:
                return RiskClassification.UNKNOWN
            before_map.update(before_profile)
            after_map.update(after_profile)

        return ApprovalPolicy.classify_change(action, before_map, after_map, environment)

    async def get_current(self, principal: Principal) -> dict[str, Any] | None:
        async with self._uow(principal) as unit:
            record = await WorkspaceSettingsRepository(unit.session).get_effective(
                workspace_id=principal.workspace_id
            )
            return serialize_version(record)

    async def list_versions(self, principal: Principal) -> list[dict[str, Any]]:
        async with self._uow(principal) as unit:
            records = await WorkspaceSettingsRepository(unit.session).list_versions(
                workspace_id=principal.workspace_id
            )
            return [
                serialized
                for record in records
                if (serialized := serialize_version(record)) is not None
            ]

    async def create_draft(
        self,
        principal: Principal,
        *,
        settings: WorkspaceSettings | None,
        expected_parent_version_id: UUID | None,
        request_id: UUID | None = None,
        _verified_step_up: bool = False,
    ) -> dict[str, Any]:
        async with self._uow(principal, request_id=request_id) as unit:
            repository = WorkspaceSettingsRepository(unit.session)
            current = await repository.get_effective(workspace_id=principal.workspace_id)
            if current is not None and expected_parent_version_id != current.id:
                raise SettingsAdminError(409, "Phiên bản cấu hình hiện hành đã thay đổi.")
            if current is None and expected_parent_version_id is not None:
                raise SettingsAdminError(409, "Phiên bản cha không còn hiện hành.")
            selected_settings = settings
            if selected_settings is None:
                if current is None:
                    raise SettingsAdminError(409, "Cần cung cấp cấu hình đầu tiên cho workspace.")
                selected_settings = WorkspaceSettings.model_validate(current.settings_json)
            if _verified_step_up:
                self._require_risk_permission(principal, current, selected_settings)
            else:
                self._require_risk_change_access(principal, current, selected_settings)
            try:
                record = await repository.create_draft(
                    workspace_id=principal.workspace_id,
                    settings=selected_settings,
                    created_by=principal.membership_id,
                    parent_version_id=current.id if current else None,
                )
            except SettingsReferenceNotFound as error:
                raise SettingsAdminError(422, str(error)) from error
            self._record_change(unit, "settings.draft_created", record, None)
            return serialize_version(record) or {}

    async def update_draft(
        self,
        principal: Principal,
        *,
        draft_id: UUID,
        expected_revision: int,
        settings: WorkspaceSettings,
        request_id: UUID | None = None,
    ) -> dict[str, Any]:
        async with self._uow(principal, request_id=request_id) as unit:
            repository = WorkspaceSettingsRepository(unit.session)
            records = await repository.list_versions(workspace_id=principal.workspace_id)
            draft = next((item for item in records if item.id == draft_id), None)
            if draft is None or draft.status != "DRAFT":
                raise SettingsAdminError(404, "Không tìm thấy bản nháp có thể sửa.")
            if draft.revision != expected_revision:
                raise SettingsAdminError(409, "Bản nháp đã thay đổi; hãy tải lại trước khi sửa.")
            parent = next((item for item in records if item.id == draft.parent_version_id), None)
            parent_settings = (
                WorkspaceSettings.model_validate(parent.settings_json) if parent else None
            )
            self._require_risk_change_access(principal, parent, settings, parent_settings)
            try:
                updated = await repository.update_draft(
                    workspace_id=principal.workspace_id,
                    draft_id=draft_id,
                    expected_revision=expected_revision,
                    settings=settings,
                )
            except SettingsReferenceNotFound as error:
                raise SettingsAdminError(422, str(error)) from error
            except SettingsVersionConflict as error:
                raise SettingsAdminError(409, str(error)) from error
            self._record_change(unit, "settings.draft_updated", updated, draft.settings_json)
            return serialize_version(updated) or {}

    async def validate_draft(self, principal: Principal, *, draft_id: UUID) -> dict[str, Any]:
        async with self._uow(principal) as unit:
            record = await self._find_version(
                WorkspaceSettingsRepository(unit.session), principal.workspace_id, draft_id
            )
            if record.status != "DRAFT":
                raise SettingsAdminError(409, "Chỉ có thể kiểm định bản nháp.")
            try:
                settings = WorkspaceSettings.model_validate(record.settings_json)
            except Exception as error:
                return {"valid": False, "errors": _validation_errors(error), "warnings": []}
            try:
                strategy_registry().get_release(settings.strategy.default_release)
            except UnknownStrategyReleaseError:
                return {
                    "valid": False,
                    "errors": [
                        {
                            "field": "strategy.default_release",
                            "message": "Strategy release không tồn tại trong registry hiện hành.",
                        }
                    ],
                    "warnings": [],
                }
            risk_profile = await unit.session.scalar(
                select(RiskProfileVersion).where(
                    RiskProfileVersion.workspace_id == principal.workspace_id,
                    RiskProfileVersion.id == settings.risk.profile_version_id,
                )
            )
            if risk_profile is None:
                return {
                    "valid": False,
                    "errors": [
                        {
                            "field": "risk.profile_version_id",
                            "message": "Risk profile không tồn tại trong workspace hiện tại.",
                        }
                    ],
                    "warnings": [],
                }
            try:
                risk_limits_from_profile(risk_profile)
            except RiskProfileRuntimeError as error:
                return {
                    "valid": False,
                    "errors": [
                        {
                            "field": "risk.profile_version_id",
                            "message": str(error),
                        }
                    ],
                    "warnings": [],
                }
            return {"valid": True, "errors": [], "warnings": []}

    async def propose_draft(
        self,
        principal: Principal,
        *,
        draft_id: UUID,
        expected_revision: int,
        reason: str,
        request_id: UUID | None = None,
    ) -> dict[str, Any]:
        """Tạo yêu cầu phê duyệt độc lập SEC-21 cho bản nháp DRAFT."""
        clean_reason = reason.strip()
        if not clean_reason:
            raise SettingsAdminError(422, "Cần lý do khi đề xuất cấu hình.")
        async with self._uow(principal, request_id=request_id) as unit:
            repository = WorkspaceSettingsRepository(unit.session)
            await repository.lock_workspace(principal.workspace_id)
            record = await self._find_version(repository, principal.workspace_id, draft_id)
            if record.status != "DRAFT":
                raise SettingsAdminError(409, "Chỉ có thể đề xuất bản nháp ở trạng thái DRAFT.")
            if record.revision != expected_revision:
                raise SettingsAdminError(409, "Revision bản nháp đã thay đổi.")
            if not hasattr(repository, "get_effective"):
                proposed = await repository.propose_draft(
                    workspace_id=principal.workspace_id,
                    draft_id=draft_id,
                    expected_revision=expected_revision,
                    proposed_by=principal.membership_id,
                )
                self._record_change(unit, "settings.proposed", proposed, None, reason=clean_reason)
                return serialize_version(proposed) or {}
            current = await repository.get_effective(workspace_id=principal.workspace_id)
            if (current.id if current else None) != record.parent_version_id:
                raise SettingsAdminError(
                    409, "Bản nháp dựa trên cấu hình cũ; hãy tạo bản nháp mới."
                )
            settings_data = record.settings_json
            base_version_id = record.parent_version_id
            settings_hash = record.settings_hash
            serialized = serialize_version(record) or {}

        approval_svc = self._resolve_approval_service()
        target = ApprovalTarget(
            action=ACTION_SETTINGS_PUBLISH,
            subject_type="workspace_settings_version",
            subject_id=draft_id,
            environment="PAPER",
            subject_version_id=draft_id,
            base_version_id=base_version_id,
            expected_revision=expected_revision,
            payload={
                "draft_id": str(draft_id),
                "base_version_id": str(base_version_id) if base_version_id else None,
                "settings_hash": settings_hash,
                "settings": settings_data,
            },
        )
        try:
            created = await approval_svc.create_request(
                principal, target, clean_reason, request_id=request_id
            )
        except ApprovalError as error:
            raise SettingsAdminError(error.status_code, error.message, code=error.code) from error

        serialized["approval_request"] = {
            "id": str(created.id),
            "status": created.status,
            "payload_hash": created.payload_hash,
            "expires_at": created.expires_at.isoformat() if created.expires_at else None,
        }
        return serialized

    async def approve_proposed(
        self,
        principal: Principal,
        *,
        draft_id: UUID,
        expected_revision: int,
        reason: str,
        approval_id: UUID | None = None,
        challenge_id: UUID | None = None,
        step_up: StepUpProof | None = None,
        request_id: UUID | None = None,
    ) -> dict[str, Any]:
        """Phê duyệt đề xuất qua `ApprovalService` dùng chung (cấm tự duyệt, SEC-21)."""
        clean_reason = reason.strip()
        if not clean_reason:
            raise SettingsAdminError(422, "Cần lý do khi phê duyệt cấu hình.")
        resolved_approval_id = approval_id
        if resolved_approval_id is None:
            async with self._uow(principal, request_id=request_id) as unit:
                repository = WorkspaceSettingsRepository(unit.session)
                if not hasattr(repository, "get_effective"):
                    await repository.lock_workspace(principal.workspace_id)
                    record = await self._find_version(repository, principal.workspace_id, draft_id)
                    if record.status != "PROPOSED":
                        raise SettingsAdminError(409, "Bản nháp chưa ở trạng thái PROPOSED.")
                    if getattr(record, "proposed_by", None) == principal.membership_id:
                        raise SettingsAdminError(
                            403, "Người duyệt cấu hình phải khác người đề xuất (maker-checker)."
                        )
                    approved = await repository.approve_proposed(
                        workspace_id=principal.workspace_id,
                        draft_id=draft_id,
                        expected_revision=expected_revision,
                        approved_by=principal.membership_id,
                        reason=clean_reason,
                    )
                    self._record_change(
                        unit, "settings.approved", approved, None, reason=clean_reason
                    )
                    return serialize_version(approved) or {}
                from trading_bot.adapters.database.repositories.approval_requests import (
                    ApprovalRequestRepository,
                )

                open_req = await ApprovalRequestRepository(unit.session).find_open_for_scope(
                    workspace_id=principal.workspace_id,
                    action=ACTION_SETTINGS_PUBLISH,
                    subject_type="workspace_settings_version",
                    subject_id=draft_id,
                )
                if open_req is None:
                    raise SettingsAdminError(
                        409,
                        "Bản nháp chưa có yêu cầu phê duyệt đang mở.",
                        code="APPROVAL_NOT_FOUND",
                    )
                if open_req.expected_revision != expected_revision:
                    raise SettingsAdminError(
                        409, "Revision yêu cầu phê duyệt không khớp.", code="APPROVAL_STALE"
                    )
                resolved_approval_id = open_req.id

        try:
            decided = await self._resolve_approval_service().decide_request(
                principal,
                resolved_approval_id,
                ApprovalDecision.APPROVE,
                clean_reason,
                challenge_id=challenge_id,
                step_up=step_up,
                request_id=request_id,
            )
        except ApprovalError as error:
            raise SettingsAdminError(error.status_code, error.message, code=error.code) from error

        async with self._uow(principal, request_id=request_id) as unit:
            record = await self._find_version(
                WorkspaceSettingsRepository(unit.session), principal.workspace_id, draft_id
            )
            serialized = serialize_version(record) or {}
        serialized["approval_request"] = {
            "id": str(decided.id),
            "status": decided.status,
            "decided_by": str(decided.decided_by) if decided.decided_by else None,
        }
        return serialized

    async def publish_draft(
        self,
        principal: Principal,
        *,
        draft_id: UUID,
        expected_revision: int,
        reason: str | None = None,
        approval_id: UUID | None = None,
        request_id: UUID | None = None,
        step_up: StepUpProof | None = None,
        _verified_step_up: bool = False,
    ) -> dict[str, Any]:
        async with self._uow(principal, request_id=request_id) as unit:
            repository = WorkspaceSettingsRepository(unit.session)
            await repository.lock_workspace(principal.workspace_id)
            record = await self._find_version(repository, principal.workspace_id, draft_id)
            if record.status != "DRAFT":
                raise SettingsAdminError(409, "Bản nháp không ở trạng thái DRAFT để publish.")
            settings = WorkspaceSettings.model_validate(record.settings_json)
            try:
                strategy_registry().get_release(settings.strategy.default_release)
            except UnknownStrategyReleaseError as error:
                raise SettingsAdminError(
                    422, "Strategy release không tồn tại trong registry hiện hành."
                ) from error
            records = await repository.list_versions(workspace_id=principal.workspace_id)
            parent = next((item for item in records if item.id == record.parent_version_id), None)
            parent_settings = (
                WorkspaceSettings.model_validate(parent.settings_json) if parent else None
            )
            self._require_risk_permission(principal, parent, settings, parent_settings)
            if not _verified_step_up and self._requires_publish_step_up(parent_settings, settings):
                await self._verify_publish_step_up(
                    principal,
                    action=ACTION_SETTINGS_PUBLISH,
                    payload=settings_publish_payload(
                        draft_id=draft_id,
                        expected_revision=expected_revision,
                        settings_hash=record.settings_hash,
                    ),
                    risk_changed=self._risk_changed(parent, settings, parent_settings),
                    step_up=step_up,
                )
            current = await repository.get_effective(workspace_id=principal.workspace_id)
            if (current.id if current else None) != record.parent_version_id:
                raise SettingsAdminError(
                    409, "Bản nháp dựa trên cấu hình cũ; hãy tạo bản nháp mới."
                )
            current_settings = (
                WorkspaceSettings.model_validate(current.settings_json) if current else None
            )
            classification = await self._classify_settings_change(
                unit.session,
                principal.workspace_id,
                current_settings,
                settings,
                action=ACTION_SETTINGS_PUBLISH,
            )
            approved_by_membership = principal.membership_id
            if ApprovalPolicy.requires_independent_approval(classification):
                if approval_id is None:
                    raise SettingsAdminError(
                        409,
                        "Thay đổi làm tăng hoặc chưa chứng minh được rủi ro; "
                        "bắt buộc có phê duyệt độc lập (SEC-21).",
                        code="APPROVAL_REQUIRED",
                    )
                try:
                    consumed = await self._resolve_approval_service().consume_request(
                        unit.session,
                        principal,
                        approval_id,
                        ACTION_SETTINGS_PUBLISH,
                        ("workspace_settings_version", draft_id),
                        expected_revision,
                    )
                except ApprovalError as error:
                    raise SettingsAdminError(
                        error.status_code, error.message, code=error.code
                    ) from error
                if consumed.decided_by is None:
                    raise SettingsAdminError(
                        403,
                        "Thiếu thông tin người phê duyệt độc lập.",
                        code="APPROVAL_CHECKER_MISSING",
                    )
                approved_by_membership = consumed.decided_by
            elif approval_id is not None:
                try:
                    consumed = await self._resolve_approval_service().consume_request(
                        unit.session,
                        principal,
                        approval_id,
                        ACTION_SETTINGS_PUBLISH,
                        ("workspace_settings_version", draft_id),
                        expected_revision,
                    )
                except ApprovalError as error:
                    raise SettingsAdminError(
                        error.status_code, error.message, code=error.code
                    ) from error
                if consumed.decided_by is not None:
                    approved_by_membership = consumed.decided_by

            current_risk = current_settings.risk if current_settings else None
            risk_changed = current_risk != settings.risk
            if risk_changed:
                await repository.lock_workspace_risk(principal.workspace_id)
            await self._guard_paper_policy_change(
                unit,
                workspace_id=principal.workspace_id,
                current_settings=current_settings,
                next_settings=settings,
                principal=principal,
            )
            risk_profile = await unit.session.scalar(
                select(RiskProfileVersion).where(
                    RiskProfileVersion.workspace_id == principal.workspace_id,
                    RiskProfileVersion.id == settings.risk.profile_version_id,
                )
            )
            if risk_profile is None:
                raise SettingsAdminError(
                    422, "Risk profile không tồn tại trong workspace hiện tại."
                )
            try:
                runtime_profile = risk_limits_from_profile(risk_profile)
            except RiskProfileRuntimeError as error:
                raise SettingsAdminError(422, str(error)) from error
            try:
                published = await repository.publish_draft(
                    workspace_id=principal.workspace_id,
                    draft_id=draft_id,
                    expected_revision=expected_revision,
                    approved_by=approved_by_membership,
                    expected_parent_version_id=record.parent_version_id,
                )
            except SettingsVersionConflict as error:
                raise SettingsAdminError(409, str(error)) from error
            self._record_change(
                unit,
                "settings.published",
                published,
                current.settings_json if current else None,
                reason=reason.strip() if reason else getattr(record, "approval_reason", None),
            )
            response = serialize_version(published) or {}
            if risk_changed:
                response["capacity"] = await self._record_capacity(
                    unit,
                    principal,
                    published,
                    settings,
                    runtime_profile.limits.account_max_open_risk_fraction,
                )
            return response

    async def rollback(
        self,
        principal: Principal,
        *,
        version: int,
        reason: str,
        approval_id: UUID | None = None,
        request_id: UUID | None = None,
        step_up: StepUpProof | None = None,
    ) -> dict[str, Any]:
        async with self._uow(principal, request_id=request_id) as unit:
            repository = WorkspaceSettingsRepository(unit.session)
            await repository.lock_workspace(principal.workspace_id)
            records = await repository.list_versions(workspace_id=principal.workspace_id)
            target = next((item for item in records if item.version == version), None)
            if target is None or target.status != "PUBLISHED":
                raise SettingsAdminError(404, "Không tìm thấy phiên bản đã publish để rollback.")
            current = await repository.get_effective(workspace_id=principal.workspace_id)
            settings = WorkspaceSettings.model_validate(target.settings_json)
            current_settings = (
                WorkspaceSettings.model_validate(current.settings_json) if current else None
            )
            current_risk = current_settings.risk if current_settings else None
            risk_changed = current_risk != settings.risk
            if risk_changed:
                await repository.lock_workspace_risk(principal.workspace_id)
            await self._guard_paper_policy_change(
                unit,
                workspace_id=principal.workspace_id,
                current_settings=current_settings,
                next_settings=settings,
                principal=principal,
            )
            self._require_risk_permission(principal, current, settings, current_settings)
            if self._requires_publish_step_up(current_settings, settings):
                await self._verify_publish_step_up(
                    principal,
                    action=ACTION_SETTINGS_ROLLBACK,
                    payload=settings_rollback_payload(
                        version=version,
                        target_settings_hash=target.settings_hash,
                        reason=reason,
                    ),
                    risk_changed=risk_changed,
                    step_up=step_up,
                )
            classification = await self._classify_settings_change(
                unit.session,
                principal.workspace_id,
                current_settings,
                settings,
                action=ACTION_SETTINGS_ROLLBACK,
            )
            approved_by_membership = principal.membership_id
            if ApprovalPolicy.requires_independent_approval(classification):
                if approval_id is None:
                    raise SettingsAdminError(
                        409,
                        "Rollback làm tăng hoặc chưa chứng minh được rủi ro; "
                        "bắt buộc có phê duyệt độc lập (SEC-21).",
                        code="APPROVAL_REQUIRED",
                    )
                try:
                    consumed = await self._resolve_approval_service().consume_request(
                        unit.session,
                        principal,
                        approval_id,
                        ACTION_SETTINGS_ROLLBACK,
                        ("workspace_settings_version", target.id),
                        target.revision,
                    )
                except ApprovalError as error:
                    raise SettingsAdminError(
                        error.status_code, error.message, code=error.code
                    ) from error
                if consumed.decided_by is None:
                    raise SettingsAdminError(
                        403,
                        "Thiếu thông tin người phê duyệt độc lập.",
                        code="APPROVAL_CHECKER_MISSING",
                    )
                approved_by_membership = consumed.decided_by

            try:
                draft = await repository.create_draft(
                    workspace_id=principal.workspace_id,
                    settings=settings,
                    created_by=principal.membership_id,
                    parent_version_id=current.id if current else None,
                )
            except SettingsReferenceNotFound as error:
                raise SettingsAdminError(422, str(error)) from error
            try:
                published = await repository.publish_draft(
                    workspace_id=principal.workspace_id,
                    draft_id=draft.id,
                    expected_revision=draft.revision,
                    approved_by=approved_by_membership,
                    expected_parent_version_id=current.id if current else None,
                )
            except SettingsVersionConflict as error:
                raise SettingsAdminError(409, str(error)) from error
            unit.record_audit(
                action="settings.rolled_back",
                target_type="workspace_settings_version",
                target_id=published.id,
                reason=reason,
                before_state=current.settings_json if current else None,
                after_state=published.settings_json,
            )
            self._enqueue(
                unit,
                "settings.rolled_back",
                published,
                {"version": version, "reason": sanitize_alert_text(reason)},
            )
            response = serialize_version(published) or {}
            if risk_changed:
                runtime_profile = await self._load_runtime_profile(unit, principal, settings)
                response["capacity"] = await self._record_capacity(
                    unit,
                    principal,
                    published,
                    settings,
                    runtime_profile.limits.account_max_open_risk_fraction,
                )
            return response

    @staticmethod
    async def _load_runtime_profile(
        unit: UnitOfWork, principal: Principal, settings: WorkspaceSettings
    ) -> Any:
        record = await unit.session.scalar(
            select(RiskProfileVersion).where(
                RiskProfileVersion.workspace_id == principal.workspace_id,
                RiskProfileVersion.id == settings.risk.profile_version_id,
            )
        )
        if record is None:
            raise SettingsAdminError(422, "Risk profile không tồn tại trong workspace hiện tại.")
        try:
            return risk_limits_from_profile(record)
        except RiskProfileRuntimeError as error:
            raise SettingsAdminError(422, str(error)) from error

    @staticmethod
    async def _record_capacity(
        unit: UnitOfWork,
        principal: Principal,
        published: WorkspaceSettingsVersion,
        settings: WorkspaceSettings,
        account_fraction: Decimal,
    ) -> dict[str, Any]:
        """I5/contract §6: đọc exposure dưới L1+L2 đang giữ, ghi breach nếu cap mới thấp hơn.

        Publish vẫn có hiệu lực; trạng thái `CAPACITY_BREACH_AFTER_TIGHTENING` được audit và đưa
        vào outbox, entry mới bị coordinator chặn tới khi exposure xuống dưới cap; protective
        monitoring giữ nguyên, không auto-flatten. Role thay đổi risk (owner/risk_admin) thấy mọi
        bot qua RLS nên phép cộng theo account là toàn workspace.
        """
        if not principal.roles & WORKSPACE_BOT_ROLES:
            raise SettingsAdminError(
                403, "Cần role có quyền xem toàn bộ bot để đánh giá capacity sau khi siết cap."
            )
        assessment = await assess_risk_capacity(
            unit.session,
            workspace_id=principal.workspace_id,
            membership_id=principal.membership_id,
            settings=settings,
            account_fraction=account_fraction,
        )
        payload = assessment.payload()
        action = (
            "risk.capacity_breach_after_tightening"
            if assessment.status is CapacityStatus.CAPACITY_BREACH_AFTER_TIGHTENING
            else "risk.capacity_assessed"
        )
        unit.record_audit(
            action=action,
            target_type="workspace_settings_version",
            target_id=published.id,
            reason=assessment.summary(),
            after_state=payload,
        )
        SettingsAdminService._enqueue(
            unit, action, published, {"version": published.version, "capacity": payload}
        )
        return payload

    @staticmethod
    async def _guard_paper_policy_change(
        unit: UnitOfWork,
        *,
        workspace_id: UUID,
        current_settings: WorkspaceSettings | None,
        next_settings: WorkspaceSettings,
        principal: Principal,
    ) -> None:
        """Không đổi fill/recovery profile khi checkpoint còn phụ thuộc lineage cũ."""
        if current_settings is None or (
            current_settings.paper_execution == next_settings.paper_execution
        ):
            return
        # RLS bot-scoped chỉ cho role workspace-wide thấy mọi bot; role khác sẽ đếm thiếu.
        if not principal.roles & WORKSPACE_BOT_ROLES:
            raise SettingsAdminError(
                403, "Cần role có quyền xem toàn bộ bot để đổi PAPER execution profile."
            )
        snapshot = await load_admin_paper_policy_counts(
            unit.session,
            workspace_id=workspace_id,
            membership_id=principal.membership_id,
        )
        if snapshot.active_intents or snapshot.open_positions or snapshot.active_reservations:
            raise SettingsAdminError(
                409,
                "Không thể đổi PAPER execution/recovery profile khi còn intent, trade hoặc "
                "risk reservation chưa kết thúc.",
            )

    def _uow(self, principal: Principal, *, request_id: UUID | None = None) -> UnitOfWork:
        return UnitOfWork(
            self._sessions,
            workspace_id=principal.workspace_id,
            actor_membership_id=principal.membership_id,
            request_id=request_id,
        )

    async def _find_version(
        self, repository: WorkspaceSettingsRepository, workspace_id: UUID, version_id: UUID
    ) -> WorkspaceSettingsVersion:
        record = next(
            (
                item
                for item in await repository.list_versions(workspace_id=workspace_id)
                if item.id == version_id
            ),
            None,
        )
        if record is None:
            raise SettingsAdminError(404, "Không tìm thấy phiên bản cấu hình.")
        return record

    @staticmethod
    def _risk_changed(
        parent: WorkspaceSettingsVersion | None,
        settings: WorkspaceSettings,
        parent_settings: WorkspaceSettings | None = None,
    ) -> bool:
        if parent_settings is None and parent is not None:
            parent_settings = WorkspaceSettings.model_validate(parent.settings_json)
        before = parent_settings.risk if parent_settings else None
        return settings.risk != before

    @classmethod
    def _require_risk_permission(
        cls,
        principal: Principal,
        parent: WorkspaceSettingsVersion | None,
        settings: WorkspaceSettings,
        parent_settings: WorkspaceSettings | None = None,
    ) -> None:
        if cls._risk_changed(parent, settings, parent_settings) and not authorize(
            principal, Permission.RISK_PROFILE_WRITE
        ):
            raise SettingsAdminError(403, "Cần quyền thay đổi hồ sơ rủi ro.")

    @staticmethod
    def _requires_publish_step_up(
        before: WorkspaceSettings | None, after: WorkspaceSettings
    ) -> bool:
        if before is None:
            return True
        return (
            before.risk != after.risk
            or before.strategy != after.strategy
            or before.market_data != after.market_data
            or before.paper_execution != after.paper_execution
            or before.runtime != after.runtime
        )

    async def _verify_publish_step_up(
        self,
        principal: Principal,
        *,
        action: str,
        payload: dict[str, Any],
        risk_changed: bool,
        step_up: StepUpProof | None = None,
    ) -> None:
        proof = resolve_step_up_proof(step_up)
        if proof is None and not self._require_action_step_up and not risk_changed:
            return
        try:
            await verify_service_step_up(
                principal,
                action_challenge_service=self._action_challenge_service,
                require_action_step_up=self._require_action_step_up,
                action=action,
                payload=payload,
                step_up=proof,
            )
        except ActionChallengeError as error:
            raise SettingsAdminError(error.status_code, error.message, code=error.code) from error

    @staticmethod
    def _require_risk_change_access(
        principal: Principal,
        parent: WorkspaceSettingsVersion | None,
        settings: WorkspaceSettings,
        parent_settings: WorkspaceSettings | None = None,
    ) -> None:
        if parent_settings is None and parent is not None:
            parent_settings = WorkspaceSettings.model_validate(parent.settings_json)
        before = parent_settings.risk if parent_settings else None
        if settings.risk != before:
            if not authorize(principal, Permission.RISK_PROFILE_WRITE):
                raise SettingsAdminError(403, "Cần quyền thay đổi hồ sơ rủi ro.")
            now = datetime.now(UTC)
            if principal.mfa_verified_at > now:
                raise SettingsAdminError(403, "Thời điểm xác thực MFA không hợp lệ.")
            if now - principal.mfa_verified_at > RECENT_MFA_LIFETIME:
                raise SettingsAdminError(403, "Cần xác thực MFA gần đây.")

    @staticmethod
    def _record_change(
        unit: UnitOfWork,
        action: str,
        record: WorkspaceSettingsVersion,
        before: object | None,
        *,
        reason: str | None = None,
    ) -> None:
        unit.record_audit(
            action=action,
            target_type="workspace_settings_version",
            target_id=record.id,
            reason=reason,
            before_state=before,
            after_state=record.settings_json,
        )
        payload: dict[str, Any] = {"version": record.version}
        if reason and reason.strip():
            payload["reason"] = sanitize_alert_text(reason)
        SettingsAdminService._enqueue(unit, action, record, payload)

    @staticmethod
    def _enqueue(
        unit: UnitOfWork,
        event_type: str,
        record: WorkspaceSettingsVersion,
        payload: dict[str, Any],
    ) -> None:
        now = datetime.now(UTC)
        unit.enqueue(
            EventEnvelope(
                event_type=event_type,
                workspace_id=unit.workspace_id,
                aggregate_type="workspace_settings_version",
                aggregate_id=record.id,
                occurred_at=now,
                correlation_id=unit.request_id,
                idempotency_key=f"{event_type}:{record.id}",
                schema_version=1,
                payload=payload,
            )
        )


def serialize_version(record: WorkspaceSettingsVersion | None) -> dict[str, Any] | None:
    """Tạo phản hồi công khai, loại bỏ đệ quy trường có tên giống thông tin bí mật."""
    if record is None:
        return None
    return {
        "id": str(record.id),
        "version": record.version,
        "parent_version_id": str(record.parent_version_id) if record.parent_version_id else None,
        "status": record.status,
        "revision": record.revision,
        "settings_hash": record.settings_hash,
        "settings": redact(record.settings_json),
        "created_by": str(record.created_by),
        "approved_by": str(record.approved_by) if record.approved_by else None,
        "published_at": record.published_at.isoformat() if record.published_at else None,
        "effective_at": record.effective_at.isoformat() if record.effective_at else None,
    }


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: "[đã ẩn]" for key in value if _SECRET_KEY.search(str(key))} | {
            key: redact(child) for key, child in value.items() if not _SECRET_KEY.search(str(key))
        }
    if isinstance(value, list):
        return [redact(child) for child in value]
    return value


def _validation_errors(error: Exception) -> list[dict[str, str]]:
    errors = getattr(error, "errors", None)
    if errors is None:
        return [{"field": "settings", "message": "Cấu hình không hợp lệ."}]
    return [
        {
            "field": ".".join(str(part) for part in detail.get("loc", ())) or "settings",
            "message": str(detail.get("msg", "Cấu hình không hợp lệ.")),
        }
        for detail in errors()
    ]
