"""Hợp đồng phân giải credential Live có phạm vi cho execution-gateway."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol

from trading_bot.adapters.binance_usdm.gateway_boundary import (
    ApiKeyCredentials,
    BinanceExecutionMode,
    validate_host_boundary,
)

BINANCE_USDM_VENUE = "BINANCE_USDM"
LIVE_ENVIRONMENT = "LIVE"
EXECUTION_GATEWAY_ROLE = "execution-gateway"


class LiveSecretBoundaryError(RuntimeError):
    """Từ chối phân giải hoặc sử dụng credential Live không đúng phạm vi."""


@dataclass(frozen=True, slots=True)
class CredentialReference:
    """Tham chiếu credential theo sàn, môi trường và account; không chứa secret."""

    reference_id: str = field(repr=False)
    venue: str
    environment: str
    account_id: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class CredentialLease:
    """Credential tạm thời do provider cấp, gắn chặt với endpoint và account."""

    reference_id: str = field(repr=False)
    venue: str
    environment: str
    account_id: str = field(repr=False)
    rest_base_url: str
    ws_base_url: str
    issued_at: datetime
    expires_at: datetime
    revoked: bool
    credentials: ApiKeyCredentials = field(repr=False)


class SecretProvider(Protocol):
    """Cổng trừu tượng; adapter triển khai chỉ được thêm sau khi Owner chọn nền tảng."""

    def resolve(self, reference: CredentialReference) -> CredentialLease:
        """Phân giải tham chiếu thành lease có thời hạn hoặc ném lỗi provider."""
        ...


def _utc_datetime(value: datetime) -> datetime | None:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        return None
    return value.astimezone(UTC)


def validate_live_credential_lease(
    lease: CredentialLease,
    *,
    account_id: str,
    rest_base_url: str,
    ws_base_url: str,
    credentials: ApiKeyCredentials | None = None,
    now: datetime | None = None,
) -> CredentialLease:
    """Kiểm tra scope và thời hạn trước khi gateway giữ credential để ký request."""
    current = _utc_datetime(now or datetime.now(UTC))
    issued_at = _utc_datetime(lease.issued_at) if isinstance(lease, CredentialLease) else None
    expires_at = _utc_datetime(lease.expires_at) if isinstance(lease, CredentialLease) else None
    if (
        not isinstance(lease, CredentialLease)
        or current is None
        or issued_at is None
        or expires_at is None
        or not isinstance(lease.reference_id, str)
        or not lease.reference_id.strip()
        or lease.venue != BINANCE_USDM_VENUE
        or lease.environment != LIVE_ENVIRONMENT
        or lease.account_id != account_id
        or lease.revoked is not False
        or not isinstance(lease.credentials, ApiKeyCredentials)
        or (credentials is not None and lease.credentials is not credentials)
        or issued_at > current
        or expires_at <= current
        or expires_at <= issued_at
        or lease.rest_base_url != rest_base_url
        or lease.ws_base_url != ws_base_url
    ):
        raise LiveSecretBoundaryError("Credential Live không hợp lệ hoặc đã hết hiệu lực.")

    try:
        validate_host_boundary(
            mode=BinanceExecutionMode.LIVE,
            rest_base_url=rest_base_url,
            ws_base_url=ws_base_url,
        )
    except Exception:
        raise LiveSecretBoundaryError("Endpoint credential Live không được phép.") from None
    return lease


def resolve_live_binance_credentials(
    *,
    provider: SecretProvider,
    reference: CredentialReference,
    process_role: str,
    mode: BinanceExecutionMode | str,
    account_id: str,
    rest_base_url: str,
    ws_base_url: str,
    now: datetime | None = None,
) -> CredentialLease:
    """Chỉ execution-gateway ở LIVE được phân giải đúng account và endpoint Binance."""
    try:
        execution_mode = BinanceExecutionMode(mode)
    except TypeError, ValueError:
        raise LiveSecretBoundaryError("Chế độ thực thi không hợp lệ.") from None

    if (
        process_role != EXECUTION_GATEWAY_ROLE
        or execution_mode is not BinanceExecutionMode.LIVE
        or not isinstance(reference, CredentialReference)
        or reference.venue != BINANCE_USDM_VENUE
        or reference.environment != LIVE_ENVIRONMENT
        or reference.account_id != account_id
        or not isinstance(reference.reference_id, str)
        or not reference.reference_id.strip()
        or not isinstance(account_id, str)
        or not account_id.strip()
    ):
        raise LiveSecretBoundaryError("Process không được phép phân giải credential Live.")

    try:
        validate_host_boundary(
            mode=execution_mode,
            rest_base_url=rest_base_url,
            ws_base_url=ws_base_url,
        )
    except Exception:
        raise LiveSecretBoundaryError("Endpoint credential Live không được phép.") from None

    try:
        lease = provider.resolve(reference)
    except Exception:
        raise LiveSecretBoundaryError("Không thể phân giải credential Live.") from None

    if (
        not isinstance(lease, CredentialLease)
        or lease.reference_id != reference.reference_id
        or lease.venue != reference.venue
        or lease.environment != reference.environment
        or lease.account_id != reference.account_id
    ):
        raise LiveSecretBoundaryError("Lease credential không khớp tham chiếu.")

    return validate_live_credential_lease(
        lease,
        account_id=account_id,
        rest_base_url=rest_base_url,
        ws_base_url=ws_base_url,
        now=now,
    )
