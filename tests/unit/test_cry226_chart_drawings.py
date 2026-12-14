"""Unit test CRY-226 (CK-8): lưu bản vẽ vào DB, sanitize chống script và CSRF."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from trading_bot.admin.web_router import router as web_router
from trading_bot.application.chart_drawings import (
    MAX_CHART_DRAWINGS,
    normalize_chart_symbol,
    sanitize_chart_drawings,
)
from trading_bot.auth.cookies import SESSION_COOKIE_BASE_NAME
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.service import AuthIdentity
from trading_bot.config.settings import AppSettings


def test_sanitize_chart_drawings_validates_types_limits_and_blocks_html() -> None:
    cleaned = sanitize_chart_drawings(
        [
            {
                "id": "line-1",
                "type": "trendline",
                "points": [
                    {"time": 1700000000, "price": 50000.5},
                    {"time": 1700003600, "price": 51000},
                ],
                "extra_ignored": "should_drop",
            },
            {
                "id": "note-1",
                "type": "text",
                "points": [{"time": 1700000000, "price": 50500}],
                "text": "Vùng hỗ trợ H1",
            },
        ]
    )
    assert len(cleaned) == 2
    assert "extra_ignored" not in cleaned[0]
    assert cleaned[1]["text"] == "Vùng hỗ trợ H1"

    with pytest.raises(ValueError, match="tối đa"):
        sanitize_chart_drawings(
            [{"type": "hline", "points": [{"time": 1700000000, "price": 100}]}]
            * (MAX_CHART_DRAWINGS + 1)
        )

    with pytest.raises(ValueError, match="HTML"):
        sanitize_chart_drawings(
            [
                {
                    "type": "text",
                    "points": [{"time": 1700000000, "price": 100}],
                    "text": "<script>alert(1)</script>",
                }
            ]
        )

    with pytest.raises(ValueError, match="Giá"):
        sanitize_chart_drawings(
            [{"type": "hline", "points": [{"time": 1700000000, "price": -5}]}]
        )

    assert normalize_chart_symbol(" btcusdt ") == "BTCUSDT"
    with pytest.raises(ValueError, match="Mã giao dịch"):
        normalize_chart_symbol("bad symbol!")


class _StubChartDrawingService:
    def __init__(self) -> None:
        self.store: dict[tuple[object, object, str], list[dict[str, object]]] = {}

    async def get_drawings(self, principal: Principal, *, symbol: str) -> dict[str, object]:
        sym = normalize_chart_symbol(symbol)
        items = self.store.get((principal.workspace_id, principal.membership_id, sym), [])
        return {
            "symbol": sym,
            "drawings": list(items),
            "updated_at": "2026-12-14T10:00:00+00:00",
        }

    async def save_drawings(
        self, principal: Principal, *, symbol: str, drawings: object
    ) -> dict[str, object]:
        sym = normalize_chart_symbol(symbol)
        cleaned = sanitize_chart_drawings(drawings)
        self.store[(principal.workspace_id, principal.membership_id, sym)] = cleaned
        return {
            "symbol": sym,
            "drawings": cleaned,
            "updated_at": "2026-12-14T10:00:00+00:00",
        }


@dataclass
class _StubAuthService:
    identity: AuthIdentity

    async def authenticate(self, session_token: str | None) -> AuthIdentity:
        del session_token
        return self.identity

    async def issue_csrf_token(self, session_token: str | None) -> str:
        del session_token
        return "valid-csrf-token"

    async def verify_csrf(self, session_token: str | None, token: str | None) -> None:
        del session_token
        if token != "valid-csrf-token":
            from fastapi import HTTPException

            raise HTTPException(status_code=403, detail="CSRF token không hợp lệ.")


def _build_client(service: _StubChartDrawingService) -> tuple[TestClient, str]:
    principal = Principal(
        user_id=uuid4(),
        membership_id=uuid4(),
        workspace_id=uuid4(),
        roles=frozenset({Role.ANALYST_REVIEWER}),
        mfa_verified_at=datetime.now(UTC),
        mfa_method=MfaMethod.TOTP,
    )
    identity = AuthIdentity(principal=principal, email="trader@crypidian.local")
    app = FastAPI()
    app.state.settings = AppSettings(app_env="local", session_idle_timeout_minutes=30)
    app.state.auth_service = _StubAuthService(identity)
    app.state.chart_drawing_service = service
    app.include_router(web_router)

    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE_BASE_NAME, "valid-session")
    return client, "valid-csrf-token"


def test_chart_drawings_api_enforces_csrf_validation_and_roundtrips() -> None:
    service = _StubChartDrawingService()
    client, csrf = _build_client(service)

    empty = client.get("/admin/api/chart/drawings", params={"symbol": "BTCUSDT"})
    assert empty.status_code == 200
    assert empty.json()["drawings"] == []

    payload = {
        "symbol": "BTCUSDT",
        "drawings": [
            {
                "id": "h1",
                "type": "hline",
                "points": [{"time": 1700000000, "price": 62000}],
            }
        ],
    }
    no_csrf = client.put("/admin/api/chart/drawings", json=payload)
    assert no_csrf.status_code == 403

    bad_xss = client.put(
        "/admin/api/chart/drawings",
        json={
            "symbol": "BTCUSDT",
            "drawings": [
                {
                    "type": "text",
                    "points": [{"time": 1700000000, "price": 62000}],
                    "text": "<img src=x onerror=alert(1)>",
                }
            ],
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert bad_xss.status_code == 422

    saved = client.put(
        "/admin/api/chart/drawings",
        json=payload,
        headers={"X-CSRF-Token": csrf},
    )
    assert saved.status_code == 200
    assert len(saved.json()["drawings"]) == 1

    loaded = client.get("/admin/api/chart/drawings", params={"symbol": "BTCUSDT"})
    assert loaded.status_code == 200
    assert loaded.json()["drawings"][0]["id"] == "h1"
    assert loaded.json()["drawings"][0]["points"][0]["price"] == 62000.0
