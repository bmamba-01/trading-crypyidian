from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    FetchedValue,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from trading_bot.adapters.database.models.base import Base, CreatedAt, UpdatedAt, UuidPrimaryKey


class Workspace(UuidPrimaryKey, CreatedAt, Base):
    __tablename__ = "workspace"
    __table_args__ = (UniqueConstraint("slug", name="uq_workspace_slug"),)

    name: Mapped[str] = mapped_column(String(120), nullable=False)
    slug: Mapped[str] = mapped_column(String(80), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="PAPER")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ACTIVE")


class UserAccount(UuidPrimaryKey, CreatedAt, UpdatedAt, Base):
    __tablename__ = "user_account"
    __table_args__ = (UniqueConstraint("email_normalized", name="uq_user_account_email"),)

    email_normalized: Mapped[str] = mapped_column(String(320), nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ACTIVE")


class UserMembership(UuidPrimaryKey, CreatedAt, Base):
    __tablename__ = "user_membership"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_user_membership_workspace_id"),
        UniqueConstraint("workspace_id", "user_id", name="uq_user_membership_workspace_user"),
        ForeignKeyConstraint(["workspace_id"], ["workspace.id"], ondelete="CASCADE"),
        ForeignKeyConstraint(["user_id"], ["user_account.id"], ondelete="CASCADE"),
        CheckConstraint(
            "status IN ('ACTIVE', 'SUSPENDED', 'REVOKED')",
            name="user_membership_status_valid",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ACTIVE")


class RoleBinding(UuidPrimaryKey, CreatedAt, Base):
    __tablename__ = "role_binding"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_role_binding_workspace_id"),
        UniqueConstraint(
            "workspace_id", "membership_id", "role", name="uq_role_binding_membership_role"
        ),
        ForeignKeyConstraint(
            ["workspace_id", "membership_id"],
            ["user_membership.workspace_id", "user_membership.id"],
            ondelete="CASCADE",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    membership_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    role: Mapped[str] = mapped_column(String(40), nullable=False)


class UserInvitation(UuidPrimaryKey, CreatedAt, Base):
    """Lời mời tham gia workspace; chỉ lưu hash token một chiều."""

    __tablename__ = "user_invitation"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_user_invitation_workspace_id"),
        UniqueConstraint("token_hash", name="uq_user_invitation_token_hash"),
        ForeignKeyConstraint(["workspace_id"], ["workspace.id"], ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["workspace_id", "invited_by"],
            ["user_membership.workspace_id", "user_membership.id"],
            name="fk_user_invitation_invited_by",
        ),
        CheckConstraint(
            "status IN ('PENDING', 'ACCEPTED', 'REVOKED', 'EXPIRED')",
            name="user_invitation_status_valid",
        ),
        Index("ix_user_invitation_workspace_status", "workspace_id", "status"),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    role: Mapped[str] = mapped_column(String(40), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    invited_by: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PasswordResetToken(UuidPrimaryKey, CreatedAt, Base):
    """Token đặt lại mật khẩu một lần do Owner cấp; chỉ lưu hash SHA-256."""

    __tablename__ = "password_reset_token"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_password_reset_token_hash"),
        ForeignKeyConstraint(["workspace_id"], ["workspace.id"], ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["workspace_id", "membership_id"],
            ["user_membership.workspace_id", "user_membership.id"],
            name="fk_password_reset_token_membership",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "issued_by_membership_id"],
            ["user_membership.workspace_id", "user_membership.id"],
            name="fk_password_reset_token_issuer",
            ondelete="RESTRICT",
        ),
        Index("ix_password_reset_token_workspace_member", "workspace_id", "membership_id"),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    membership_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    issued_by_membership_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Session(UuidPrimaryKey, CreatedAt, Base):
    __tablename__ = "session"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_session_workspace_id"),
        UniqueConstraint("token_hash", name="uq_session_token_hash"),
        CheckConstraint(
            "mfa_method IS NULL OR mfa_method = 'TOTP'",
            name="session_mfa_method_valid",
        ),
        ForeignKeyConstraint(["workspace_id"], ["workspace.id"], ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["workspace_id", "membership_id"],
            ["user_membership.workspace_id", "user_membership.id"],
            ondelete="CASCADE",
        ),
        Index("ix_session_workspace_expires", "workspace_id", "expires_at"),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    membership_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        server_default=func.now(),
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    csrf_token_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    mfa_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    mfa_method: Mapped[str | None] = mapped_column(String(16), nullable=True)


class ActionChallengeRecord(UuidPrimaryKey, CreatedAt, Base):
    """Challenge step-up một lần gắn phiên, hành động và hash payload WYSIWYS (SEC-20)."""

    __tablename__ = "action_challenge"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_action_challenge_workspace_id"),
        ForeignKeyConstraint(["workspace_id"], ["workspace.id"], ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["workspace_id", "membership_id"],
            ["user_membership.workspace_id", "user_membership.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "session_id"],
            ["session.workspace_id", "session.id"],
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "status IN ('PENDING', 'VERIFIED', 'CONSUMED', 'CANCELLED')",
            name="action_challenge_status_valid",
        ),
        CheckConstraint("length(trim(action)) > 0", name="action_challenge_action_nonempty"),
        CheckConstraint(
            "length(payload_hash) = 64 "
            "AND payload_hash = lower(payload_hash) "
            "AND payload_hash !~ '[^0-9a-f]'",
            name="action_challenge_payload_hash_sha256",
        ),
        CheckConstraint(
            "verification_token_hash IS NULL OR ("
            "length(verification_token_hash) = 64 "
            "AND verification_token_hash = lower(verification_token_hash) "
            "AND verification_token_hash !~ '[^0-9a-f]')",
            name="action_challenge_token_hash_sha256",
        ),
        CheckConstraint(
            "expires_at > created_at AND expires_at <= created_at + interval '300 seconds'",
            name="action_challenge_ttl_valid",
        ),
        CheckConstraint(
            "max_attempts = 5 AND failed_attempts >= 0 AND failed_attempts <= max_attempts",
            name="action_challenge_attempts_valid",
        ),
        CheckConstraint(
            "(status = 'CONSUMED') = (consumed_at IS NOT NULL)",
            name="action_challenge_consumed_consistent",
        ),
        CheckConstraint(
            "(status = 'CANCELLED') = (cancelled_at IS NOT NULL)",
            name="action_challenge_cancelled_consistent",
        ),
        CheckConstraint(
            "(status NOT IN ('VERIFIED', 'CONSUMED')) OR (verified_at IS NOT NULL)",
            name="action_challenge_verified_consistent",
        ),
        Index(
            "ix_action_challenge_session_lookup",
            "workspace_id",
            "session_id",
            "action",
            "status",
        ),
        Index("ix_action_challenge_expiry", "workspace_id", "expires_at"),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    membership_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    session_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    action: Mapped[str] = mapped_column(String(80), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    failed_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    verification_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MfaFactor(UuidPrimaryKey, CreatedAt, Base):
    __tablename__ = "mfa_factor"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_mfa_factor_workspace_id"),
        ForeignKeyConstraint(
            ["workspace_id", "membership_id"],
            ["user_membership.workspace_id", "user_membership.id"],
            ondelete="CASCADE",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    membership_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    factor_type: Mapped[str] = mapped_column(String(24), nullable=False)
    secret_reference: Mapped[str] = mapped_column(String(240), nullable=False)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_counter: Mapped[int | None] = mapped_column(Integer, nullable=True)


class TelegramBinding(UuidPrimaryKey, CreatedAt, Base):
    __tablename__ = "telegram_binding"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_telegram_binding_workspace_id"),
        Index(
            "uq_telegram_binding_active_user",
            "workspace_id",
            "telegram_user_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
        Index(
            "uq_telegram_binding_active_membership",
            "workspace_id",
            "membership_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
        ForeignKeyConstraint(
            ["workspace_id", "membership_id"],
            ["user_membership.workspace_id", "user_membership.id"],
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "signal_thread_id IS NULL OR signal_thread_id > 0",
            name="telegram_binding_signal_thread_positive",
        ),
        CheckConstraint(
            "report_thread_id IS NULL OR report_thread_id > 0",
            name="telegram_binding_report_thread_positive",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    membership_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    telegram_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # TG-4: topic trong chat riêng của bot; None = gửi vào chat chính như trước.
    signal_thread_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    report_thread_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class TradingAccount(UuidPrimaryKey, CreatedAt, UpdatedAt, Base):
    __tablename__ = "trading_account"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_trading_account_workspace_id"),
        UniqueConstraint("workspace_id", "name", name="uq_trading_account_workspace_name"),
        ForeignKeyConstraint(["workspace_id"], ["workspace.id"], ondelete="CASCADE"),
        CheckConstraint("max_notional >= 0", name="max_notional_nonnegative"),
        Index("ix_trading_account_workspace_mode_status", "workspace_id", "mode", "status"),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    venue: Mapped[str] = mapped_column(String(32), nullable=False, default="binance_usdm")
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="PAPER")
    environment: Mapped[str] = mapped_column(String(16), nullable=False, default="local")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="DISABLED")
    max_notional: Mapped[Decimal] = mapped_column(Numeric(38, 18, asdecimal=True), nullable=False)


class PaperAccountSeed(UuidPrimaryKey, CreatedAt, Base):
    """Số dư seed bất biến của một synthetic PAPER account."""

    __tablename__ = "paper_account_seed"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "bot_id", "trading_account_id"],
            ["bot_instance.workspace_id", "bot_instance.id", "bot_instance.trading_account_id"],
            name="fk_paper_account_seed_bot_account",
        ),
        Index("ix_paper_account_seed_bot_scope", "workspace_id", "bot_id", "trading_account_id"),
        UniqueConstraint(
            "workspace_id", "trading_account_id", name="uq_paper_account_seed_workspace_account"
        ),
        UniqueConstraint(
            "workspace_id", "idempotency_key", name="uq_paper_account_seed_idempotency"
        ),
        ForeignKeyConstraint(
            ["workspace_id", "trading_account_id"],
            ["trading_account.workspace_id", "trading_account.id"],
            name="fk_paper_account_seed_account",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "source_settings_version_id"],
            ["workspace_settings_version.workspace_id", "workspace_settings_version.id"],
            name="fk_paper_account_seed_settings",
        ),
        CheckConstraint("initial_equity > 0", name="initial_equity_positive"),
        CheckConstraint(
            "length(source_settings_hash) = 64 "
            "AND source_settings_hash = lower(source_settings_hash) "
            "AND source_settings_hash !~ '[^0-9a-f]'",
            name="source_settings_hash_sha256",
        ),
        CheckConstraint(
            "quote_asset = upper(quote_asset) AND quote_asset ~ '^[A-Z0-9]{2,16}$'",
            name="quote_asset_valid",
        ),
    )

    bot_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        nullable=False,
        server_default=text("NULLIF(current_setting('app.bot_id', true), '')::uuid"),
    )
    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    trading_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    quote_asset: Mapped[str] = mapped_column(String(16), nullable=False)
    initial_equity: Mapped[Decimal] = mapped_column(Numeric(38, 18, asdecimal=True), nullable=False)
    source_settings_version_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    source_settings_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(240), nullable=False)


class SecretReference(UuidPrimaryKey, CreatedAt, Base):
    __tablename__ = "secret_reference"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_secret_reference_workspace_id"),
        UniqueConstraint(
            "workspace_id", "provider", "reference_key", name="uq_secret_reference_key"
        ),
        ForeignKeyConstraint(["workspace_id"], ["workspace.id"], ondelete="CASCADE"),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    reference_key: Mapped[str] = mapped_column(String(240), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ACTIVE")


class ConfigVersion(UuidPrimaryKey, CreatedAt, Base):
    __tablename__ = "config_version"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "bot_id", "trading_account_id"],
            ["bot_instance.workspace_id", "bot_instance.id", "bot_instance.trading_account_id"],
            name="fk_config_version_bot_account",
        ),
        Index("ix_config_version_bot_scope", "workspace_id", "bot_id", "trading_account_id"),
        UniqueConstraint("workspace_id", "id", name="uq_config_version_workspace_id"),
        ForeignKeyConstraint(["workspace_id"], ["workspace.id"], ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["workspace_id", "trading_account_id"],
            ["trading_account.workspace_id", "trading_account.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "parent_version_id"],
            ["config_version.workspace_id", "config_version.id"],
        ),
        UniqueConstraint(
            "workspace_id", "trading_account_id", "version", name="uq_config_version_number"
        ),
    )

    bot_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        nullable=False,
        server_default=text("NULLIF(current_setting('app.bot_id', true), '')::uuid"),
    )
    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    trading_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    parent_version_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    config_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WorkspaceSettingsVersion(UuidPrimaryKey, CreatedAt, Base):
    __tablename__ = "workspace_settings_version"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_workspace_settings_version_id"),
        UniqueConstraint("workspace_id", "version", name="uq_workspace_settings_version_number"),
        ForeignKeyConstraint(["workspace_id"], ["workspace.id"], ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["workspace_id", "parent_version_id"],
            ["workspace_settings_version.workspace_id", "workspace_settings_version.id"],
        ),
        ForeignKeyConstraint(
            ["workspace_id", "created_by"],
            ["user_membership.workspace_id", "user_membership.id"],
            name="fk_workspace_settings_created_by",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "proposed_by"],
            ["user_membership.workspace_id", "user_membership.id"],
            name="fk_workspace_settings_proposed_by",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "approved_by"],
            ["user_membership.workspace_id", "user_membership.id"],
            name="fk_workspace_settings_approved_by",
        ),
        CheckConstraint("version >= 1", name="workspace_settings_version_positive"),
        CheckConstraint("schema_version >= 1", name="workspace_settings_schema_positive"),
        CheckConstraint("revision >= 1", name="workspace_settings_revision_positive"),
        CheckConstraint(
            "status IN ('DRAFT', 'PROPOSED', 'APPROVED', 'PUBLISHED', 'RETIRED')",
            name="workspace_settings_status_valid",
        ),
        Index("ix_workspace_settings_effective", "workspace_id", "status", "effective_at"),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    parent_version_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    settings_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    settings_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="DRAFT")
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    proposed_by: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    proposed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_by: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approval_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    effective_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RiskProfileVersion(UuidPrimaryKey, CreatedAt, Base):
    __tablename__ = "risk_profile_version"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_risk_profile_version_workspace_id"),
        UniqueConstraint("workspace_id", "name", "version", name="uq_risk_profile_version_name"),
        ForeignKeyConstraint(["workspace_id"], ["workspace.id"], ondelete="CASCADE"),
        CheckConstraint(
            "max_risk_fraction >= 0 AND max_risk_fraction <= 1", name="risk_fraction_range"
        ),
        CheckConstraint(
            "max_open_risk_fraction > 0 AND max_open_risk_fraction <= 1",
            name="open_risk_fraction_range",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    max_risk_fraction: Mapped[Decimal] = mapped_column(
        Numeric(12, 10, asdecimal=True), nullable=False
    )
    max_open_risk_fraction: Mapped[Decimal] = mapped_column(
        Numeric(12, 10, asdecimal=True), nullable=False, default=Decimal("1.0")
    )
    settings: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class ApprovalRequest(UuidPrimaryKey, CreatedAt, Base):
    __tablename__ = "approval_request"
    __table_args__ = (
        CheckConstraint(
            "(bot_id IS NULL) = (trading_account_id IS NULL)",
            name="approval_request_bot_scope_consistent",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "bot_id", "trading_account_id"],
            ["bot_instance.workspace_id", "bot_instance.id", "bot_instance.trading_account_id"],
            name="fk_approval_request_bot_account",
        ),
        Index("ix_approval_request_bot_scope", "workspace_id", "bot_id", "trading_account_id"),
        UniqueConstraint("workspace_id", "id", name="uq_approval_request_workspace_id"),
        ForeignKeyConstraint(["workspace_id"], ["workspace.id"], ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["workspace_id", "trading_account_id"],
            ["trading_account.workspace_id", "trading_account.id"],
        ),
        ForeignKeyConstraint(
            ["workspace_id", "requested_by"],
            ["user_membership.workspace_id", "user_membership.id"],
            name="fk_approval_request_requested_by_membership",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "decided_by"],
            ["user_membership.workspace_id", "user_membership.id"],
            name="fk_approval_request_decided_by_membership",
        ),
        ForeignKeyConstraint(
            ["requested_by_user_id"],
            ["user_account.id"],
            name="fk_approval_request_requested_by_user",
        ),
        ForeignKeyConstraint(
            ["decided_by_user_id"],
            ["user_account.id"],
            name="fk_approval_request_decided_by_user",
        ),
        CheckConstraint(
            "status IN ("
            "'PENDING', 'APPROVED', 'REJECTED', 'EXPIRED', 'CONSUMED', 'STALE', 'CANCELLED'"
            ")",
            name="status_valid",
        ),
        CheckConstraint(
            "decided_by IS NULL OR decided_by <> requested_by",
            name="no_self_approval",
        ),
        CheckConstraint(
            "requested_by_user_id IS NULL OR decided_by_user_id IS NULL "
            "OR decided_by_user_id <> requested_by_user_id",
            name="no_self_approval_user",
        ),
        CheckConstraint("required_approvals = 1", name="required_approvals_one"),
        CheckConstraint("schema_version >= 1", name="schema_positive"),
        CheckConstraint(
            "(status = 'CONSUMED') = (consumed_at IS NOT NULL)",
            name="consumed_consistent",
        ),
        Index("ix_approval_request_workspace_status", "workspace_id", "status"),
        Index(
            "ix_approval_request_open_scope",
            "workspace_id",
            "action",
            "subject_type",
            "subject_id",
            postgresql_where=text("status IN ('PENDING', 'APPROVED')"),
        ),
    )

    bot_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    trading_account_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    environment: Mapped[str] = mapped_column(String(24), nullable=False, default="PAPER")
    subject_type: Mapped[str] = mapped_column(String(48), nullable=False)
    subject_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    subject_version_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    base_version_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    expected_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    canonical_payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    required_approvals: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    requested_by: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    requested_by_user_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    decided_by: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    decided_by_user_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="PENDING")
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    decision_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WatchlistVersion(UuidPrimaryKey, CreatedAt, Base):
    __tablename__ = "watchlist_version"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_watchlist_version_workspace_id"),
        UniqueConstraint("workspace_id", "name", "version", name="uq_watchlist_version_name"),
        ForeignKeyConstraint(["workspace_id"], ["workspace.id"], ondelete="CASCADE"),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="DRAFT")


class WatchlistItem(UuidPrimaryKey, CreatedAt, Base):
    __tablename__ = "watchlist_item"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_watchlist_item_workspace_id"),
        UniqueConstraint(
            "workspace_id", "watchlist_version_id", "symbol", name="uq_watchlist_item_symbol"
        ),
        ForeignKeyConstraint(
            ["workspace_id", "watchlist_version_id"],
            ["watchlist_version.workspace_id", "watchlist_version.id"],
            ondelete="CASCADE",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    watchlist_version_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    weight: Mapped[Decimal] = mapped_column(
        Numeric(12, 10, asdecimal=True), nullable=False, default=1
    )


class StrategyRelease(UuidPrimaryKey, CreatedAt, Base):
    __tablename__ = "strategy_release"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_strategy_release_workspace_id"),
        UniqueConstraint("workspace_id", "name", "version", name="uq_strategy_release_version"),
        ForeignKeyConstraint(["workspace_id"], ["workspace.id"], ondelete="CASCADE"),
        Index("ix_strategy_release_workspace_status", "workspace_id", "status"),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="DRAFT")
    recipe: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(128), nullable=False)


class OutboxEvent(UuidPrimaryKey, CreatedAt, Base):
    __tablename__ = "outbox_event"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_outbox_event_workspace_id"),
        UniqueConstraint(
            "workspace_id", "event_type", "idempotency_key", name="uq_outbox_event_idempotency"
        ),
        ForeignKeyConstraint(["workspace_id"], ["workspace.id"], ondelete="CASCADE"),
        CheckConstraint("schema_version >= 1", name="outbox_schema_version_positive"),
        CheckConstraint("attempts >= 0", name="outbox_attempts_nonnegative"),
        CheckConstraint(
            "status IN ('PENDING', 'PROCESSING', 'DELIVERED', 'DEAD')",
            name="outbox_status_valid",
        ),
        Index("ix_outbox_event_ready", "workspace_id", "status", "available_at", "created_at"),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    event_type: Mapped[str] = mapped_column(String(160), nullable=False)
    aggregate_type: Mapped[str] = mapped_column(String(80), nullable=False)
    aggregate_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    correlation_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(240), nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    lease_owner: Mapped[str | None] = mapped_column(String(120), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(120), nullable=True)


class ConsumerReceipt(UuidPrimaryKey, CreatedAt, Base):
    __tablename__ = "consumer_receipt"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_consumer_receipt_workspace_id"),
        UniqueConstraint(
            "workspace_id", "outbox_event_id", "consumer_name", name="uq_consumer_receipt_event"
        ),
        ForeignKeyConstraint(["workspace_id"], ["workspace.id"], ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["workspace_id", "outbox_event_id"],
            ["outbox_event.workspace_id", "outbox_event.id"],
            ondelete="CASCADE",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    outbox_event_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    consumer_name: Mapped[str] = mapped_column(String(120), nullable=False)
    processed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AuditEvent(UuidPrimaryKey, Base):
    __tablename__ = "audit_event"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_audit_event_workspace_id"),
        UniqueConstraint("workspace_id", "seq", name="uq_audit_event_workspace_seq"),
        ForeignKeyConstraint(["workspace_id"], ["workspace.id"], ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["workspace_id", "actor_membership_id"],
            ["user_membership.workspace_id", "user_membership.id"],
        ),
        Index("ix_audit_event_workspace_time", "workspace_id", "occurred_at"),
        CheckConstraint("seq >= 1", name="seq_positive"),
        CheckConstraint(
            "prev_hash = 'GENESIS' OR length(prev_hash) = 64",
            name="prev_hash_valid",
        ),
        CheckConstraint("length(row_hash) = 64", name="row_hash_sha256"),
        CheckConstraint("length(db_role) > 0", name="db_role_nonempty"),
        {"implicit_returning": False},
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    actor_membership_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    action: Mapped[str] = mapped_column(String(120), nullable=False)
    target_type: Mapped[str] = mapped_column(String(80), nullable=False)
    target_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    before_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    after_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    request_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Các cột chuỗi băm bất biến do trigger DB tự điền khi INSERT (SEC-33).
    seq: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=FetchedValue())
    prev_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, server_default=FetchedValue()
    )
    row_hash: Mapped[str] = mapped_column(String(64), nullable=False, server_default=FetchedValue())
    db_role: Mapped[str] = mapped_column(String(64), nullable=False, server_default=FetchedValue())
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=FetchedValue()
    )
    # Ngữ cảnh bảo mật bổ sung cho audit sự kiện SEC-32 (không lưu token/secret thô).
    session_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(160), nullable=True)
    outcome: Mapped[str | None] = mapped_column(String(24), nullable=True)


class AuthRateLimitState(Base):
    """Trạng thái giới hạn thử xác thực/lockout chia sẻ giữa các replica (SEC-08).

    Khóa chính ``scope_key`` chỉ lưu tiền tố ``scope_type`` kèm SHA-256 hex, tuyệt đối
    không lưu IP, email hay slug workspace dạng rõ để tránh lộ PII hoặc dò tài khoản.
    """

    __tablename__ = "auth_rate_limit_state"
    __table_args__ = (
        CheckConstraint("failures >= 0", name="failures_nonnegative"),
        CheckConstraint(
            "scope_type IN ('ip', 'email', 'pair', 'account', "
            "'familiar', 'step_up', 'telegram_link')",
            name="scope_type_valid",
        ),
        CheckConstraint(
            "scope_key ~ '^[a-z][a-z0-9_]*:[0-9a-f]{64}$'",
            name="scope_key_hashed",
        ),
        Index("ix_auth_rate_limit_state_updated_at", "updated_at"),
    )

    scope_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    scope_type: Mapped[str] = mapped_column(String(32), nullable=False)
    failures: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    window_started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
