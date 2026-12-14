"""Kiểm thử đơn vị cho CRY-537:
- Lượt đọc nền (polling/SSE) không gia hạn ``last_seen_at`` và vẫn hết hạn theo idle timeout.
- Trang chi tiết bot ẩn/hiện thao tác quản trị theo đúng quyền thực tế của từng vai trò.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pyotp
from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient
from tests.unit.test_sec09_12_session_lifecycle import (
    BASE_TIME,
    _auth_headers,
    _MemorySecrets,
    _MemorySessionFactory,
    _MemoryStore,
    _seed_workspace_member,
    _VirtualClock,
)

from trading_bot.admin.live_monitor_router import router as live_monitor_router
from trading_bot.admin.web_router import router as admin_web_router
from trading_bot.app import create_app
from trading_bot.auth.cookies import session_cookie_name
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.service import AuthIdentity, AuthService
from trading_bot.config.settings import AppSettings


def test_background_reads_do_not_refresh_session_last_seen_at_and_expire_on_idle() -> None:
    """Lượt đọc nền không được gia hạn last_seen_at; thao tác người dùng thì có."""
    clock = _VirtualClock(BASE_TIME)
    store = _MemoryStore()
    secrets_provider = _MemorySecrets()
    sessions = _MemorySessionFactory(store, clock)
    settings = AppSettings(
        app_env="test",
        process_role="admin-web",
        session_idle_timeout_minutes=30,
    )
    app = create_app(
        settings,
        session_factory=sessions,  # type: ignore[arg-type]
        secret_provider=secrets_provider,
    )
    pw = "Correct Horse Battery Staple 2026!"
    ws, _, mem, totp_secret = _seed_workspace_member(
        store, secrets_provider, role=Role.OWNER, slug="bg-ws", password=pw, now=clock()
    )
    cookie_name = session_cookie_name(settings)

    with TestClient(app) as client:
        app.state.auth_service = AuthService(
            sessions,  # type: ignore[arg-type]
            secrets_provider,
            idle_timeout=timedelta(minutes=30),
            last_seen_refresh_interval=timedelta(minutes=1),
            clock=clock,
        )
        app.state.bot_admin_service = SimpleNamespace(
            list_bots=AsyncMock(return_value=[]),
        )
        app.state.live_monitor_service = SimpleNamespace(
            read=AsyncMock(
                return_value={
                    "bot_ids": [],
                    "events": [],
                    "cursor": BASE_TIME.isoformat(),
                    "state": None,
                }
            )
        )
        app.state.dashboard_realtime_service = SimpleNamespace(
            snapshot=AsyncMock(return_value={"fp": "x", "changed": False})
        )
        code = pyotp.TOTP(totp_secret).at(clock())
        login_resp = client.post(
            "/api/v1/auth/login",
            json={
                "workspace_slug": ws.slug,
                "email": "owner@example.test",
                "password": pw,
                "code": code,
            },
        )
        assert login_resp.status_code == 200
        cookie_val = login_resp.cookies.get(cookie_name)
        assert cookie_val is not None
        (session_row,) = [s for s in store.sessions.values() if s.membership_id == mem.id]
        initial_seen = session_row.last_seen_at

        # Sau 10 phút: poll nền KHÔNG làm thay đổi last_seen_at.
        clock.advance(minutes=10)
        bg1 = client.get("/admin/api/live/snapshot", headers=_auth_headers(cookie_name, cookie_val))
        assert bg1.status_code == 200
        assert session_row.last_seen_at == initial_seen

        # Thao tác chủ động của người dùng CÓ gia hạn last_seen_at.
        fg = client.get("/api/v1/auth/me", headers=_auth_headers(cookie_name, cookie_val))
        assert fg.status_code == 200
        assert session_row.last_seen_at == BASE_TIME + timedelta(minutes=10)

        # Sau thêm 25 phút chỉ có poll nền (vẫn trong 30p kể từ fg, last_seen_at không đổi).
        clock.advance(minutes=25)
        bg2 = client.get("/admin/api/live/snapshot", headers=_auth_headers(cookie_name, cookie_val))
        assert bg2.status_code == 200
        assert session_row.last_seen_at == BASE_TIME + timedelta(minutes=10)

        # Quá 30 phút idle (thêm 6 phút = 31p kể từ fg) -> bị 401 hết hạn phiên.
        clock.advance(minutes=6)
        expired = client.get(
            "/admin/api/live/snapshot", headers=_auth_headers(cookie_name, cookie_val)
        )
        assert expired.status_code == 401


def _bot_detail_client(role: Role) -> TestClient:
    app = FastAPI()
    app.include_router(admin_web_router)
    app.include_router(live_monitor_router)
    app.state.templates = Jinja2Templates(directory="src/trading_bot/templates")
    ws = UUID("11111111-1111-1111-1111-111111111111")
    bot_id = UUID("22222222-2222-2222-2222-222222222222")
    identity = AuthIdentity(
        email=f"{role.value}@crypidian.test",
        principal=Principal(
            user_id=uuid4(),
            membership_id=uuid4(),
            workspace_id=ws,
            roles=frozenset({role}),
            mfa_verified_at=datetime.now(UTC),
            mfa_method=MfaMethod.TOTP,
            session_id=uuid4(),
        ),
    )
    app.state.auth_service = SimpleNamespace(
        authenticate=AsyncMock(return_value=identity),
        issue_csrf_token=AsyncMock(return_value="csrf-cry537"),
    )
    bot_payload = {
        "id": str(bot_id),
        "name": "Bot Demo",
        "status": "PAUSED",
        "environment": "PAPER",
        "control_revision": 1,
        "versions": [
            {
                "id": str(uuid4()),
                "status": "PUBLISHED",
                "revision": 1,
                "overlay": {"strategy_id": "h03-v3-1h"},
            },
            {
                "id": str(uuid4()),
                "status": "DRAFT",
                "revision": 2,
                "overlay": {"strategy_id": "h03-v3-1h"},
            },
        ],
    }
    app.state.bot_admin_service = SimpleNamespace(
        get_bot=AsyncMock(return_value=bot_payload),
        list_proposal_backtests=AsyncMock(
            return_value=[
                {
                    "id": str(uuid4()),
                    "created_at": "2026-11-16T00:00:00+00:00",
                    "target": "exit",
                    "verdict": "BETTER",
                    "draftable": True,
                    "baseline": {"trades": 12, "net_pnl": "10", "max_drawdown": "2"},
                    "variant": {"trades": 14, "net_pnl": "20", "max_drawdown": "1.5"},
                }
            ]
        ),
    )
    app.state.bot_operations_service = SimpleNamespace(
        for_principal=lambda _p: SimpleNamespace(
            bot_status=AsyncMock(return_value=bot_payload),
        )
    )
    app.state.bot_grant_service = SimpleNamespace(
        require=AsyncMock(return_value=None),
        has_permission=AsyncMock(return_value=True),
    )
    app.state.settings_admin_service = SimpleNamespace(
        get_current=AsyncMock(return_value={"settings": {"universe": ["BTCUSDT"]}})
    )
    app.state.strategy_release_service = SimpleNamespace(has_workspace_state=lambda _ws: False)
    app.state.bot_reporting_service = SimpleNamespace(
        get_bot_report=AsyncMock(
            return_value=SimpleNamespace(
                as_dict=lambda: {"totals": {}, "positions": [], "trades": []}
            )
        ),
        list_market_series=AsyncMock(return_value={}),
        get_market_bars=AsyncMock(return_value=None),
    )
    app.state.settings = AppSettings(app_env="test", process_role="admin-web")
    client = TestClient(app)
    client.cookies.set(session_cookie_name(app.state.settings), "stub-cookie")
    return client


def test_bot_detail_hides_unauthorized_admin_actions_by_role() -> None:
    """Nút/biểu mẫu thao tác trên /admin/bots/{id} chỉ hiện khi role có quyền tương ứng."""
    bot_id = "22222222-2222-2222-2222-222222222222"

    reviewer_html = _bot_detail_client(Role.ANALYST_REVIEWER).get(f"/admin/bots/{bot_id}").text
    assert f"/admin/bots/{bot_id}/pause" not in reviewer_html
    assert f"/admin/bots/{bot_id}/resume" not in reviewer_html
    assert f"/admin/bots/{bot_id}/disable" not in reviewer_html
    assert f"/admin/bots/{bot_id}/config-drafts" not in reviewer_html
    assert "/ai-proposals/" not in reviewer_html

    op_html = _bot_detail_client(Role.OPERATOR).get(f"/admin/bots/{bot_id}").text
    assert f"/admin/bots/{bot_id}/pause" in op_html
    assert f"/admin/bots/{bot_id}/resume" in op_html
    assert f"/admin/bots/{bot_id}/disable" not in op_html
    assert f"/admin/bots/{bot_id}/config-drafts" not in op_html
    assert "/ai-proposals/" not in op_html

    strat_html = _bot_detail_client(Role.STRATEGY_ADMIN).get(f"/admin/bots/{bot_id}").text
    assert f"/admin/bots/{bot_id}/pause" not in strat_html
    assert f"/admin/bots/{bot_id}/resume" not in strat_html
    assert f"/admin/bots/{bot_id}/disable" not in strat_html
    assert f"/admin/bots/{bot_id}/config-drafts" in strat_html
    assert "/validate" in strat_html
    assert "/publish" in strat_html
    assert "/ai-proposals/" in strat_html

    owner_html = _bot_detail_client(Role.OWNER).get(f"/admin/bots/{bot_id}").text
    assert f"/admin/bots/{bot_id}/pause" in owner_html
    assert f"/admin/bots/{bot_id}/resume" in owner_html
    assert f"/admin/bots/{bot_id}/disable" in owner_html
    assert f"/admin/bots/{bot_id}/config-drafts" in owner_html
    assert "/validate" in owner_html
    assert "/publish" in owner_html
