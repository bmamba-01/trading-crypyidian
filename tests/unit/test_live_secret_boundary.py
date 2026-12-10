from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from trading_bot.adapters.binance_usdm.gateway import BinanceUsdMExchangeGateway
from trading_bot.adapters.binance_usdm.gateway_boundary import (
    ApiKeyCredentials,
    BinanceExecutionMode,
)
from trading_bot.adapters.secrets.live_credentials import (
    CredentialLease,
    CredentialReference,
    LiveSecretBoundaryError,
    resolve_live_binance_credentials,
)

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
REST_HOST = "https://fapi.binance.com"
WS_HOST = "wss://fstream.binance.com"


class FakeSecretProvider:
    def __init__(
        self, lease: CredentialLease | None = None, error: Exception | None = None
    ) -> None:
        self.lease = lease
        self.error = error
        self.references: list[CredentialReference] = []

    def resolve(self, reference: CredentialReference) -> CredentialLease:
        self.references.append(reference)
        if self.error is not None:
            raise self.error
        assert self.lease is not None
        return self.lease


def _reference(**changes: str) -> CredentialReference:
    values = {
        "reference_id": "vault-ref-0001",
        "venue": "BINANCE_USDM",
        "environment": "LIVE",
        "account_id": "account-001",
    }
    values.update(changes)
    return CredentialReference(**values)


def _lease(reference: CredentialReference, **changes: object) -> CredentialLease:
    values: dict[str, object] = {
        "reference_id": reference.reference_id,
        "venue": reference.venue,
        "environment": reference.environment,
        "account_id": reference.account_id,
        "rest_base_url": REST_HOST,
        "ws_base_url": WS_HOST,
        "issued_at": datetime(2020, 1, 1, tzinfo=UTC),
        "expires_at": datetime(2099, 1, 1, tzinfo=UTC),
        "revoked": False,
        "credentials": ApiKeyCredentials("synthetic-api-key", "synthetic-api-secret"),
    }
    values.update(changes)
    return CredentialLease(**values)


def _resolve(
    provider: FakeSecretProvider,
    *,
    reference: CredentialReference | None = None,
    process_role: str = "execution-gateway",
    mode: BinanceExecutionMode | str = BinanceExecutionMode.LIVE,
    rest_base_url: str = REST_HOST,
    ws_base_url: str = WS_HOST,
) -> CredentialLease:
    return resolve_live_binance_credentials(
        provider=provider,
        reference=reference or _reference(),
        process_role=process_role,
        mode=mode,
        account_id="account-001",
        rest_base_url=rest_base_url,
        ws_base_url=ws_base_url,
        now=NOW,
    )


def test_execution_gateway_resolves_scoped_live_lease() -> None:
    reference = _reference()
    lease = _lease(reference)
    provider = FakeSecretProvider(lease)

    resolved = _resolve(provider, reference=reference)

    assert resolved is lease
    assert provider.references == [reference]


@pytest.mark.parametrize(
    ("process_role", "mode", "reference"),
    [
        ("admin-web", BinanceExecutionMode.LIVE, _reference()),
        ("trainer-worker", BinanceExecutionMode.LIVE, _reference()),
        ("research-worker", BinanceExecutionMode.LIVE, _reference()),
        ("signal-worker", BinanceExecutionMode.LIVE, _reference()),
        ("execution-gateway", BinanceExecutionMode.PAPER, _reference()),
        ("execution-gateway", BinanceExecutionMode.DEMO, _reference()),
        ("execution-gateway", BinanceExecutionMode.LIVE, _reference(environment="PAPER")),
        ("execution-gateway", BinanceExecutionMode.LIVE, _reference(venue="BINANCE_SPOT")),
        ("execution-gateway", BinanceExecutionMode.LIVE, _reference(account_id="other-account")),
    ],
)
def test_non_gateway_or_wrong_mode_scope_cannot_resolve_live_secret(
    process_role: str,
    mode: BinanceExecutionMode,
    reference: CredentialReference,
) -> None:
    provider = FakeSecretProvider(_lease(reference))

    with pytest.raises(LiveSecretBoundaryError):
        _resolve(provider, process_role=process_role, mode=mode, reference=reference)

    assert provider.references == []


@pytest.mark.parametrize(
    "lease_changes",
    [
        {"reference_id": ""},
        {"reference_id": "other-reference"},
        {"venue": "BINANCE_SPOT"},
        {"environment": "PAPER"},
        {"account_id": "other-account"},
        {"rest_base_url": "https://demo-fapi.binance.com"},
        {"ws_base_url": "wss://stream.binancefuture.com"},
        {"expires_at": NOW},
        {"issued_at": NOW + timedelta(seconds=1)},
        {"issued_at": NOW.replace(tzinfo=None)},
        {"revoked": True},
        {"credentials": None},
    ],
)
def test_invalid_or_revoked_lease_fails_closed(lease_changes: dict[str, object]) -> None:
    reference = _reference()
    provider = FakeSecretProvider(_lease(reference, **lease_changes))

    with pytest.raises(LiveSecretBoundaryError):
        _resolve(provider, reference=reference)


def test_provider_failure_is_sanitized_and_does_not_fallback() -> None:
    provider = FakeSecretProvider(error=RuntimeError("synthetic-api-secret leaked"))

    with pytest.raises(LiveSecretBoundaryError) as caught:
        _resolve(provider)

    assert "synthetic-api-secret" not in str(caught.value)
    assert caught.value.__suppress_context__ is True
    assert len(provider.references) == 1


def test_unapproved_host_is_rejected_before_provider_call() -> None:
    reference = _reference()
    provider = FakeSecretProvider(_lease(reference))

    with pytest.raises(LiveSecretBoundaryError):
        _resolve(provider, rest_base_url="https://example.invalid")

    assert provider.references == []


def test_reference_and_lease_repr_do_not_expose_secret_material() -> None:
    reference = _reference()
    lease = _lease(reference)

    assert "vault-ref-0001" not in repr(reference)
    assert "synthetic-api-key" not in repr(lease)
    assert "synthetic-api-secret" not in repr(lease)


def test_live_gateway_requires_the_resolved_lease_and_gateway_role() -> None:
    reference = _reference()
    lease = _resolve(FakeSecretProvider(_lease(reference)), reference=reference)
    gateway_args = {
        "account_id": "account-001",
        "mode": BinanceExecutionMode.LIVE,
        "rest_base_url": REST_HOST,
        "ws_base_url": WS_HOST,
        "credentials": lease.credentials,
        "transport": object(),
    }

    with pytest.raises(LiveSecretBoundaryError):
        BinanceUsdMExchangeGateway(**gateway_args)
    with pytest.raises(LiveSecretBoundaryError):
        BinanceUsdMExchangeGateway(
            **gateway_args,
            process_role="admin-web",
            credential_lease=lease,
        )

    gateway = BinanceUsdMExchangeGateway(
        **gateway_args,
        process_role="execution-gateway",
        credential_lease=lease,
    )

    assert gateway._mode is BinanceExecutionMode.LIVE


def test_paper_or_demo_gateway_cannot_accept_live_lease() -> None:
    reference = _reference()
    lease = _resolve(FakeSecretProvider(_lease(reference)), reference=reference)

    with pytest.raises(LiveSecretBoundaryError):
        BinanceUsdMExchangeGateway(
            account_id="account-001",
            mode=BinanceExecutionMode.DEMO,
            rest_base_url="https://demo-fapi.binance.com",
            ws_base_url="wss://demo-fstream.binance.com",
            credentials=lease.credentials,
            transport=object(),
            credential_lease=lease,
        )
