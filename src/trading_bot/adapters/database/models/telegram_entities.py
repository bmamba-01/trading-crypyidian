"""Ledger Telegram của MB-07a/07b."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from trading_bot.adapters.database.models.base import Base, CreatedAt, UpdatedAt, UuidPrimaryKey


class TelegramLinkRequest(UuidPrimaryKey, CreatedAt, Base):
    """Digest của mã deep link; mã thô chỉ rời service một lần."""

    __tablename__ = "telegram_link_request"
    __table_args__ = (
        UniqueConstraint("workspace_id", "token_digest", name="uq_telegram_link_digest"),
        UniqueConstraint("workspace_id", "id", name="uq_telegram_link_request_workspace_id"),
        ForeignKeyConstraint(["workspace_id"], ["workspace.id"], ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["workspace_id", "membership_id"],
            ["user_membership.workspace_id", "user_membership.id"],
            name="fk_telegram_link_request_membership",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "created_by"],
            ["user_membership.workspace_id", "user_membership.id"],
            name="fk_telegram_link_request_created_by",
        ),
        CheckConstraint("length(token_digest) = 64", name="telegram_link_digest_sha256"),
        CheckConstraint("expires_at > created_at", name="telegram_link_expiry_valid"),
        Index("ix_telegram_link_request_expiry", "workspace_id", "expires_at"),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    membership_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    created_by: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    token_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TelegramBindingChallenge(UuidPrimaryKey, CreatedAt, Base):
    """Nonce một lần, ràng buộc callback với mã liên kết và Telegram user."""

    __tablename__ = "telegram_binding_challenge"
    __table_args__ = (
        UniqueConstraint("workspace_id", "callback_digest", name="uq_telegram_callback_digest"),
        UniqueConstraint("workspace_id", "id", name="uq_telegram_challenge_workspace_id"),
        ForeignKeyConstraint(["workspace_id"], ["workspace.id"], ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["workspace_id", "membership_id"],
            ["user_membership.workspace_id", "user_membership.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "link_request_id"],
            ["telegram_link_request.workspace_id", "telegram_link_request.id"],
            ondelete="CASCADE",
        ),
        CheckConstraint("length(callback_digest) = 64", name="telegram_callback_digest_sha256"),
        CheckConstraint("expires_at > created_at", name="telegram_callback_expiry_valid"),
        Index("ix_telegram_binding_challenge_expiry", "workspace_id", "expires_at"),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    membership_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    link_request_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    telegram_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    callback_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TelegramUpdateReceipt(UuidPrimaryKey, CreatedAt, Base):
    """`update_id` đã nhận theo workspace: dedup bền vững (SEC-36, ruling 38).

    Không UPDATE; chỉ xóa được hàng quá 7 ngày (policy `receipt_purge`, retention).
    """

    __tablename__ = "telegram_update_receipt"
    __table_args__ = (
        UniqueConstraint("workspace_id", "update_id", name="uq_telegram_update_receipt_update"),
        CheckConstraint("update_id > 0", name="update_id_positive"),
        ForeignKeyConstraint(["workspace_id"], ["workspace.id"], ondelete="CASCADE"),
        # Retention 7 ngày quét theo thời điểm nhận (fix round 1 minor 3).
        Index("ix_telegram_update_receipt_created", "workspace_id", "created_at"),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    update_id: Mapped[int] = mapped_column(BigInteger, nullable=False)


class TelegramSignalSubscription(UuidPrimaryKey, CreatedAt, UpdatedAt, Base):
    """Opt-in signal Telegram của một thành viên cho một bot cụ thể."""

    __tablename__ = "telegram_signal_subscription"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_telegram_signal_subscription_workspace_id"),
        UniqueConstraint(
            "workspace_id", "bot_id", "id", name="uq_telegram_signal_subscription_workspace_bot_id"
        ),
        UniqueConstraint(
            "workspace_id",
            "membership_id",
            "bot_id",
            name="uq_telegram_signal_subscription_member_bot",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "membership_id"],
            ["user_membership.workspace_id", "user_membership.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "bot_id"],
            ["bot_instance.workspace_id", "bot_instance.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "telegram_binding_id"],
            ["telegram_binding.workspace_id", "telegram_binding.id"],
            ondelete="CASCADE",
        ),
        CheckConstraint("telegram_chat_id > 0", name="telegram_signal_chat_id_positive"),
        *(
            CheckConstraint(
                f"jsonb_typeof({name}) = 'array' AND jsonb_array_length({name}) <= 100",
                name=f"telegram_signal_{name}_filter_valid",
            )
            for name in ("symbols", "timeframes", "directions", "strategy_ids", "setup_codes")
        ),
        CheckConstraint(
            "jsonb_typeof(delivery_policy) = 'object'",
            name="telegram_signal_delivery_policy_object",
        ),
        Index(
            "ix_telegram_signal_subscription_ready",
            "workspace_id",
            "bot_id",
            "enabled",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    membership_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    bot_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    telegram_binding_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    telegram_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    symbols: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    timeframes: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    directions: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    strategy_ids: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    setup_codes: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    delivery_policy: Mapped[dict[str, object]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )


class TelegramSignalDelivery(UuidPrimaryKey, CreatedAt, Base):
    """Delivery ledger idempotent gắn một candidate decision với một subscription."""

    __tablename__ = "telegram_signal_delivery"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_telegram_signal_delivery_workspace_id"),
        UniqueConstraint(
            "workspace_id",
            "subscription_id",
            "decision_id",
            name="uq_telegram_signal_delivery_decision",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "bot_id", "subscription_id"],
            [
                "telegram_signal_subscription.workspace_id",
                "telegram_signal_subscription.bot_id",
                "telegram_signal_subscription.id",
            ],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "decision_id"],
            ["bot_decision.workspace_id", "bot_decision.id"],
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "status IN ('PENDING', 'PROCESSING', 'SENT', 'EXPIRED', 'DEAD', 'FILTERED', "
            "'SUPPRESSED')",
            name="telegram_signal_delivery_status_valid",
        ),
        CheckConstraint("attempts >= 0", name="telegram_signal_delivery_attempts_nonnegative"),
        CheckConstraint(
            "(status = 'SENT') = (sent_at IS NOT NULL)",
            name="telegram_signal_delivery_sent_consistent",
        ),
        Index(
            "ix_telegram_signal_delivery_ready",
            "workspace_id",
            "status",
            "available_at",
        ),
        # TG-2: đọc lịch sử tin của subscription khi chống spam (migration c3e5a7b9d1f4).
        Index(
            "ix_telegram_signal_delivery_subscription_sent",
            "workspace_id",
            "subscription_id",
            "sent_at",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    bot_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    subscription_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    decision_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    lease_owner: Mapped[str | None] = mapped_column(String(120), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(120), nullable=True)


class TelegramTradeNotification(UuidPrimaryKey, CreatedAt, Base):
    """TG-3: delivery idempotent của một thông báo kết quả trade PAPER tới một subscription.

    Khóa ``(workspace_id, subscription_id, trade_id, kind)`` bảo đảm mỗi sự kiện mở/đóng của một
    trade chỉ có một hàng cho mỗi chat; chạy lại worker không tạo tin trùng. Không FK tới
    ``trade`` để thao tác reset ledger PAPER dev không bị chặn (migration d5f7b9c1e3a6).
    """

    __tablename__ = "telegram_trade_notification"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_telegram_trade_notification_workspace_id"),
        UniqueConstraint(
            "workspace_id",
            "subscription_id",
            "trade_id",
            "kind",
            name="uq_telegram_trade_notification_event",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "bot_id", "subscription_id"],
            [
                "telegram_signal_subscription.workspace_id",
                "telegram_signal_subscription.bot_id",
                "telegram_signal_subscription.id",
            ],
            ondelete="CASCADE",
            name="fk_telegram_trade_notification_subscription",
        ),
        CheckConstraint(
            "kind IN ('OPENED', 'CLOSED')", name="telegram_trade_notification_kind_valid"
        ),
        CheckConstraint(
            "status IN ('PENDING', 'PROCESSING', 'SENT', 'DEAD', 'FILTERED')",
            name="telegram_trade_notification_status_valid",
        ),
        CheckConstraint("attempts >= 0", name="telegram_trade_notification_attempts_nonnegative"),
        CheckConstraint(
            "(status = 'SENT') = (sent_at IS NOT NULL)",
            name="telegram_trade_notification_sent_consistent",
        ),
        Index(
            "ix_telegram_trade_notification_ready",
            "workspace_id",
            "bot_id",
            "status",
            "available_at",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    bot_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    subscription_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    trade_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="PENDING", server_default=text("'PENDING'")
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    lease_owner: Mapped[str | None] = mapped_column(String(120), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(120), nullable=True)


class TelegramPaperReportDelivery(UuidPrimaryKey, CreatedAt, Base):
    """TG-3: delivery idempotent của tin tổng hợp PAPER định kỳ cho một chat trong một cửa sổ.

    Khóa ``(workspace_id, telegram_chat_id, window_start)``: một chat nhận đúng một tin tổng hợp
    cho mỗi cửa sổ, kể cả khi chat theo dõi nhiều bot hoặc worker khởi động lại.
    """

    __tablename__ = "telegram_paper_report_delivery"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id", "id", name="uq_telegram_paper_report_delivery_workspace_id"
        ),
        UniqueConstraint(
            "workspace_id",
            "telegram_chat_id",
            "window_start",
            name="uq_telegram_paper_report_delivery_window",
        ),
        ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            ondelete="CASCADE",
            name="fk_telegram_paper_report_delivery_workspace",
        ),
        CheckConstraint("telegram_chat_id > 0", name="telegram_paper_report_chat_id_positive"),
        CheckConstraint("window_end > window_start", name="telegram_paper_report_window_valid"),
        CheckConstraint(
            "status IN ('PENDING', 'PROCESSING', 'SENT', 'DEAD', 'FILTERED')",
            name="telegram_paper_report_status_valid",
        ),
        CheckConstraint("attempts >= 0", name="telegram_paper_report_attempts_nonnegative"),
        CheckConstraint(
            "(status = 'SENT') = (sent_at IS NOT NULL)",
            name="telegram_paper_report_sent_consistent",
        ),
        Index(
            "ix_telegram_paper_report_delivery_ready",
            "workspace_id",
            "status",
            "available_at",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    telegram_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    window_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="PENDING", server_default=text("'PENDING'")
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    lease_owner: Mapped[str | None] = mapped_column(String(120), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(120), nullable=True)


class TelegramSignalLifecycleNotification(UuidPrimaryKey, CreatedAt, Base):
    """WP-07B: delivery idempotent của cập nhật vòng đời tín hiệu (INVALIDATION/EXPIRY)."""

    __tablename__ = "telegram_signal_lifecycle_notification"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_telegram_signal_lifecycle_workspace_id"),
        UniqueConstraint(
            "workspace_id",
            "subscription_id",
            "decision_id",
            "event_kind",
            name="uq_telegram_signal_lifecycle_event",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "bot_id", "subscription_id"],
            [
                "telegram_signal_subscription.workspace_id",
                "telegram_signal_subscription.bot_id",
                "telegram_signal_subscription.id",
            ],
            ondelete="CASCADE",
            name="fk_telegram_signal_lifecycle_subscription",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "decision_id"],
            ["bot_decision.workspace_id", "bot_decision.id"],
            ondelete="CASCADE",
            name="fk_telegram_signal_lifecycle_decision",
        ),
        CheckConstraint(
            "event_kind IN ('INVALIDATION', 'EXPIRY')",
            name="telegram_signal_lifecycle_kind_valid",
        ),
        CheckConstraint(
            "status IN ('PENDING', 'PROCESSING', 'SENT', 'DEAD', 'FILTERED', 'SUPPRESSED')",
            name="telegram_signal_lifecycle_status_valid",
        ),
        CheckConstraint("attempts >= 0", name="telegram_signal_lifecycle_attempts_nonnegative"),
        CheckConstraint(
            "(status = 'SENT') = (sent_at IS NOT NULL)",
            name="telegram_signal_lifecycle_sent_consistent",
        ),
        Index(
            "ix_telegram_signal_lifecycle_ready",
            "workspace_id",
            "bot_id",
            "status",
            "available_at",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    bot_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    subscription_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    decision_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    event_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    reason_code: Mapped[str] = mapped_column(String(80), nullable=False)
    detail_vi: Mapped[str] = mapped_column(String(300), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="PENDING", server_default=text("'PENDING'")
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    lease_owner: Mapped[str | None] = mapped_column(String(120), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(120), nullable=True)


class OwnerNotificationRecipientManifest(UuidPrimaryKey, CreatedAt, Base):
    """Snapshot tập Owner recipient cho mỗi outbox event (WP-04F / CRY-479).

    Luôn ghi manifest kể cả khi ``recipient_count = 0`` để khóa cứng tập người nhận
    (late link không được nhận sự kiện đã resolve trước đó).
    """

    __tablename__ = "owner_notification_recipient_manifest"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_owner_notif_manifest_workspace_id"),
        UniqueConstraint("workspace_id", "outbox_event_id", name="uq_owner_notif_manifest_event"),
        ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            ondelete="CASCADE",
            name="fk_owner_notif_manifest_workspace",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "outbox_event_id"],
            ["outbox_event.workspace_id", "outbox_event.id"],
            ondelete="CASCADE",
            name="fk_owner_notif_manifest_outbox_event",
        ),
        CheckConstraint(
            "recipient_count >= 0",
            name="owner_notif_manifest_recipient_count_nonnegative",
        ),
        Index("ix_owner_notif_manifest_resolved", "workspace_id", "resolved_at"),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    outbox_event_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    resolved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    recipient_count: Mapped[int] = mapped_column(Integer, nullable=False)


class OwnerNotificationDelivery(UuidPrimaryKey, CreatedAt, Base):
    """Delivery ledger riêng theo từng Owner Telegram binding (WP-04F / CRY-479)."""

    __tablename__ = "owner_notification_delivery"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_owner_notif_delivery_workspace_id"),
        UniqueConstraint(
            "workspace_id",
            "outbox_event_id",
            "telegram_binding_id",
            name="uq_owner_notif_delivery_event_binding",
        ),
        ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            ondelete="CASCADE",
            name="fk_owner_notif_delivery_workspace",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "manifest_id"],
            [
                "owner_notification_recipient_manifest.workspace_id",
                "owner_notification_recipient_manifest.id",
            ],
            ondelete="CASCADE",
            name="fk_owner_notif_delivery_manifest",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "outbox_event_id"],
            ["outbox_event.workspace_id", "outbox_event.id"],
            ondelete="CASCADE",
            name="fk_owner_notif_delivery_outbox_event",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "telegram_binding_id"],
            ["telegram_binding.workspace_id", "telegram_binding.id"],
            ondelete="CASCADE",
            name="fk_owner_notif_delivery_binding",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "membership_id"],
            ["user_membership.workspace_id", "user_membership.id"],
            ondelete="CASCADE",
            name="fk_owner_notif_delivery_membership",
        ),
        CheckConstraint(
            "state IN ('PENDING', 'PROCESSING', 'SENT', 'DEAD', 'CANCELLED')",
            name="owner_notif_delivery_state_valid",
        ),
        CheckConstraint("attempts >= 0", name="owner_notif_delivery_attempts_nonnegative"),
        CheckConstraint(
            "(state IN ('SENT', 'DEAD', 'CANCELLED')) = (completed_at IS NOT NULL)",
            name="owner_notif_delivery_completed_consistent",
        ),
        CheckConstraint(
            "(state = 'PROCESSING') = (lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL)",
            name="owner_notif_delivery_lease_consistent",
        ),
        Index(
            "ix_owner_notif_delivery_claim_ready",
            "workspace_id",
            "state",
            "available_at",
            "created_at",
        ),
    )

    workspace_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    manifest_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    outbox_event_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    telegram_binding_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    membership_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    state: Mapped[str] = mapped_column(
        String(24), nullable=False, default="PENDING", server_default=text("'PENDING'")
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    lease_owner: Mapped[str | None] = mapped_column(String(120), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(120), nullable=True)


# Tên bí danh chuẩn hóa tương thích ngược
TelegramSignalSubscriptionRecord = TelegramSignalSubscription
TelegramSignalDeliveryRecord = TelegramSignalDelivery
TelegramSignalFilterRecord = TelegramSignalSubscription
