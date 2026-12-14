"""Kiểm tra request polling không kéo dài phiên nhưng vẫn theo policy của endpoint."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from starlette.requests import Request

from trading_bot.app import create_app
from trading_bot.auth.dependencies import current_identity
from trading_bot.auth.policy import Principal, Role
from trading_bot.auth.service import AuthIdentity
from trading_bot.auth.session_activity import session_activity_enabled
from trading_bot.config.settings import AppSettings


async def _request_activity(
    *, method: str = "GET", headers: list[tuple[bytes, bytes]] | None = None, query: bytes = b""
) -> bool:
    app = create_app(AppSettings(app_env="test"))
    identity = AuthIdentity(
        principal=Principal(
            user_id=uuid4(),
            membership_id=uuid4(),
            workspace_id=uuid4(),
            roles=frozenset({Role.OWNER}),
            mfa_verified_at=datetime.now(UTC),
        ),
        email="owner@example.test",
    )
    observed: list[bool] = []

    class TrackingAuthService:
        async def authenticate(self, _cookie_value: str | None) -> AuthIdentity:
            observed.append(session_activity_enabled())
            return identity

    request = Request(
        {
            "type": "http",
            "method": method,
            "scheme": "http",
            "server": ("testserver", 80),
            "client": ("testclient", 50000),
            "root_path": "",
            "path": "/admin/api/poll",
            "raw_path": b"/admin/api/poll",
            "query_string": query,
            "headers": headers or [],
            "app": app,
        }
    )
    await current_identity(request, TrackingAuthService())  # type: ignore[arg-type]
    assert len(observed) == 1
    return observed[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "headers", "query", "expected"),
    [
        ("GET", [(b"x-crypidian-background", b"1")], b"", False),
        ("GET", [], b"background=1", False),
        ("GET", [], b"", True),
        ("POST", [(b"x-crypidian-background", b"1")], b"", True),
    ],
)
async def test_current_identity_marks_only_explicit_safe_background_reads(
    method: str,
    headers: list[tuple[bytes, bytes]],
    query: bytes,
    expected: bool,
) -> None:
    assert await _request_activity(method=method, headers=headers, query=query) is expected
