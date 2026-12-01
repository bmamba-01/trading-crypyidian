"""Pydantic schema cho API inbox và phê duyệt độc lập (SEC-21/Task3)."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from trading_bot.domain.approvals import ApprovalDecision


class CreateApprovalRequest(BaseModel):
    """Client chỉ gửi resource reference, expected_revision và reason; server resolve payload."""

    model_config = ConfigDict(extra="forbid")

    action: str = Field(min_length=2, max_length=64)
    subject_type: str = Field(min_length=2, max_length=48)
    subject_id: UUID
    subject_version_id: UUID | None = None
    base_version_id: UUID | None = None
    expected_revision: int | None = Field(default=None, ge=0)
    environment: str = Field(default="PAPER", min_length=2, max_length=24)
    bot_id: UUID | None = None
    trading_account_id: UUID | None = None
    reason: str = Field(min_length=1, max_length=500)


class ApprovalDecisionRequest(BaseModel):
    """Quyết định APPROVE/REJECT kèm lý do và bằng chứng step-up SEC-20."""

    model_config = ConfigDict(extra="forbid")

    decision: ApprovalDecision
    reason: str = Field(min_length=1, max_length=500)
    challenge_id: UUID | None = None
    code: str | None = Field(default=None, min_length=4, max_length=16)
    step_up_token: str | None = Field(default=None, min_length=8, max_length=256)


class ApprovalCancelRequest(BaseModel):
    """Yêu cầu hủy approval từ maker hoặc OWNER."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=500)


class ApprovalSummaryItem(BaseModel):
    """Tóm tắt một mục trong inbox approval."""

    id: UUID
    workspace_id: UUID
    bot_id: UUID | None
    trading_account_id: UUID | None
    action: str
    environment: str
    subject_type: str
    subject_id: UUID
    expected_revision: int | None
    status: str
    payload_hash_prefix: str
    requested_by: UUID
    decided_by: UUID | None
    reason: str | None
    decision_reason: str | None
    created_at: datetime
    decided_at: datetime | None
    expires_at: datetime | None
    consumed_at: datetime | None
    can_decide: bool
    can_cancel: bool


class ApprovalDetailResponse(ApprovalSummaryItem):
    """Chi tiết đầy đủ (đã khử nhạy cảm) của một approval request."""

    payload_hash: str
    subject_version_id: UUID | None
    base_version_id: UUID | None
    schema_version: int
    required_approvals: int
    canonical_payload: dict[str, Any]


class ApprovalListResponse(BaseModel):
    """Danh sách inbox có phân trang."""

    items: list[ApprovalSummaryItem]
    total: int
    limit: int
    offset: int
    has_more: bool


__all__ = [
    "ApprovalCancelRequest",
    "ApprovalDecisionRequest",
    "ApprovalDetailResponse",
    "ApprovalListResponse",
    "ApprovalSummaryItem",
    "CreateApprovalRequest",
]
