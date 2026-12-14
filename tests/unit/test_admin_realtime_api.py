"""Unit test cho Real-time API Endpoint GET /admin/api/dashboard/realtime (WP-04)."""

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from fastapi.testclient import TestClient

from trading_bot.app import create_app
from trading_bot.auth.policy import Principal, Role
from trading_bot.auth.router import current_identity
from trading_bot.auth.service import AuthIdentity
from trading_bot.config.settings import AppSettings

WORKSPACE = UUID("9b2299f1-a58e-45c7-b0ad-83feb0862510")
BOT1_ID = UUID("77117cc4-6c7f-407e-8f23-948d740a46c2")
BOT2_ID = UUID("88228dd5-7d8e-518f-9a34-059e851b57d3")
MEMBERSHIP = UUID("a93c4b18-f76c-4cfb-9bad-9e0aee5ccadc")
USER_ID = UUID("d33fa90f-697d-43bd-8b8f-0a89f3e97f57")


class MockBotAdminService:
    """Stub service quản trị bot."""

    def __init__(self) -> None:
        self.bots = [
            {
                "id": str(BOT1_ID),
                "name": "Binance BTC Breakout H03",
                "status": "ENABLED",
                "account": {"mode": "PAPER", "status": "ACTIVE"},
            },
            {
                "id": str(BOT2_ID),
                "name": "Binance ETH Trend H01",
                "status": "PAUSED",
                "account": {"mode": "PAPER", "status": "ACTIVE"},
            },
        ]

    async def list_bots(self, principal: Principal) -> list[dict[str, Any]]:
        assert principal.workspace_id == WORKSPACE
        return self.bots

    async def get_bot(self, principal: Principal, *, bot_id: UUID) -> dict[str, Any]:
        assert principal.workspace_id == WORKSPACE
        return next((b for b in self.bots if b["id"] == str(bot_id)), self.bots[0])


class MockOperationsService:
    """Stub service thao tác runtime của bot và workspace."""

    def __init__(self) -> None:
        self.kill_state = "ACTIVE"
        self.revision = 3
        self.runtimes = [
            {
                "id": str(BOT1_ID),
                "name": "Binance BTC Breakout H03",
                "status": "ENABLED",
                "entry_state": "ENABLED",
                "readiness": "READY",
                "entry_allowed": True,
                "control_revision": 5,
            },
            {
                "id": str(BOT2_ID),
                "name": "Binance ETH Trend H01",
                "status": "PAUSED",
                "entry_state": "PAUSED",
                "readiness": "DEGRADED",
                "entry_allowed": False,
                "control_revision": 2,
            },
        ]

    def for_principal(self, principal: Principal) -> MockOperationsService:
        return self

    async def list_bots(self) -> list[dict[str, Any]]:
        return self.runtimes

    async def bot_status(self, bot_id: UUID) -> dict[str, Any]:
        return next((r for r in self.runtimes if r["id"] == str(bot_id)), self.runtimes[0])

    async def workspace_status(self) -> dict[str, Any]:
        return {
            "kill_state": self.kill_state,
            "revision": self.revision,
            "account_mode": "PAPER",
            "bots": self.runtimes,
        }


class MockReportingTotals:
    """Đối tượng giả lập ReportTotals."""

    def __init__(self, closed: int, won: int, net_pnl: Decimal) -> None:
        self.closed_trade_count = closed
        self.winning_trade_count = won
        self.net_pnl = net_pnl


class MockReportingReport:
    """Đối tượng giả lập WorkspaceAggregateReport."""

    def __init__(self, totals_dict: dict[str, MockReportingTotals]) -> None:
        self.totals = totals_dict


class MockReportingService:
    """Stub service báo cáo tổng hợp."""

    def __init__(self, should_fail: bool = False) -> None:
        self.should_fail = should_fail
        self.called_query: Any = None

    async def get_workspace_report(self, query: Any, principal: Principal) -> Any:
        assert principal.workspace_id == WORKSPACE
        self.called_query = query
        if self.should_fail:
            from trading_bot.application.bot_reporting import BotReportError

            raise BotReportError(500, "LEDGER_READ_FAILED", "Không đọc được sổ cái")
        return MockReportingReport(
            {
                "USDT": MockReportingTotals(
                    closed=10, won=7, net_pnl=Decimal("152.500000000000000000")
                )
            }
        )


def _create_authenticated_client(
    admin_service: MockBotAdminService | None = None,
    ops_service: MockOperationsService | None = None,
    reporting_service: MockReportingService | None = None,
) -> TestClient:
    app = create_app(AppSettings(app_env="test"))
    principal = Principal(
        workspace_id=WORKSPACE,
        membership_id=MEMBERSHIP,
        user_id=USER_ID,
        roles=frozenset({Role.OWNER}),
        mfa_verified_at=datetime.now(UTC),
    )
    app.dependency_overrides[current_identity] = lambda: AuthIdentity(
        principal=principal, email="owner@crypidian.test"
    )
    app.state.bot_admin_service = admin_service or MockBotAdminService()
    app.state.bot_operations_service = ops_service or MockOperationsService()
    if reporting_service is not None:
        app.state.bot_reporting_service = reporting_service
    return TestClient(app)


class MockUnauthenticatedAuthService:
    """Stub service trả về 401 khi chưa xác thực."""

    async def authenticate(self, cookie_value: str | None) -> AuthIdentity:
        from trading_bot.auth.service import AuthenticationFailure

        raise AuthenticationFailure(401, "Chưa đăng nhập hoặc phiên đã hết hạn.")


def test_realtime_api_requires_authentication() -> None:
    """Endpoint từ chối truy cập nếu không có phiên đăng nhập hợp lệ."""
    app = create_app(AppSettings(app_env="test"))
    app.state.auth_service = MockUnauthenticatedAuthService()
    client = TestClient(app)
    response = client.get("/admin/api/dashboard/realtime")
    # Chưa đăng nhập -> 401 Unauthorized
    assert response.status_code == 401


def test_realtime_api_returns_expected_structure_and_headers() -> None:
    """Endpoint trả về đúng cấu trúc JSON, no-store cache header và tính toán KPI."""
    client = _create_authenticated_client()
    response = client.get("/admin/api/dashboard/realtime")

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"

    data = response.json()
    assert "server_time" in data
    assert "iso" in data["server_time"]
    assert "vn" in data["server_time"]
    assert "vn_time" in data["server_time"]

    assert data["bot_count"] == 2
    assert data["ready_count"] == 1  # 1 bot READY, 1 bot DEGRADED

    workspace = data["workspace"]
    assert workspace["kill_state"] == "ACTIVE"
    assert workspace["revision"] == 3

    bots = data["bots"]
    assert len(bots) == 2

    bot1 = next(b for b in bots if b["id"] == str(BOT1_ID))
    assert bot1["name"] == "Binance BTC Breakout H03"
    assert bot1["status"] == "ENABLED"
    assert bot1["account_mode"] == "PAPER"
    assert bot1["readiness"] == "READY"
    assert bot1["entry_allowed"] is True
    assert bot1["control_revision"] == 5

    bot2 = next(b for b in bots if b["id"] == str(BOT2_ID))
    assert bot2["name"] == "Binance ETH Trend H01"
    assert bot2["status"] == "PAUSED"
    assert bot2["readiness"] == "DEGRADED"
    assert bot2["entry_allowed"] is False

    assert data["metrics"] == {}


def test_realtime_api_with_reporting_metrics() -> None:
    """Endpoint trích xuất thành công KPI hiệu suất khi reporting service khả dụng."""
    reporting_svc = MockReportingService(should_fail=False)
    client = _create_authenticated_client(reporting_service=reporting_svc)

    response = client.get("/admin/api/dashboard/realtime")
    assert response.status_code == 200

    data = response.json()
    metrics = data["metrics"]
    assert metrics["total_closed_trades"] == 10
    assert metrics["net_pnl"] == "152.500000000000000000"
    assert metrics["win_rate"] == 70.0


def test_realtime_api_handles_reporting_service_failure_gracefully() -> None:
    """Endpoint không bị crash nếu service báo cáo ném ngoại lệ."""
    reporting_svc = MockReportingService(should_fail=True)
    client = _create_authenticated_client(reporting_service=reporting_svc)

    response = client.get("/admin/api/dashboard/realtime")
    assert response.status_code == 200

    data = response.json()
    assert data["metrics"] == {}
    assert data["bot_count"] == 2


def test_realtime_api_reflects_runtime_status_changes() -> None:
    """Endpoint phản ánh chính xác khi workspace bị KILLED."""
    ops = MockOperationsService()
    ops.kill_state = "KILLED"
    ops.revision = 4
    for r in ops.runtimes:
        r["entry_allowed"] = False

    client = _create_authenticated_client(ops_service=ops)
    response = client.get("/admin/api/dashboard/realtime")
    assert response.status_code == 200

    data = response.json()
    assert data["workspace"]["kill_state"] == "KILLED"
    assert data["workspace"]["revision"] == 4
    assert all(b["entry_allowed"] is False for b in data["bots"])


def test_realtime_api_delta_fingerprint_returns_unchanged() -> None:
    """Endpoint trả về status: unchanged khi client gửi đúng fingerprint hiện tại."""
    ops = MockOperationsService()
    client = _create_authenticated_client(ops_service=ops)

    # Lần 1: Chưa có fingerprint -> nhận full data kèm fingerprint
    resp1 = client.get("/admin/api/dashboard/realtime")
    assert resp1.status_code == 200
    data1 = resp1.json()
    assert data1["status"] == "updated"
    fp = data1.get("fingerprint")
    assert fp is not None

    # Lần 2: Gửi kèm fingerprint -> trả về status: unchanged
    resp2 = client.get(f"/admin/api/dashboard/realtime?fp={fp}")
    assert resp2.status_code == 200
    data2 = resp2.json()
    assert data2["status"] == "unchanged"
    assert data2["fingerprint"] == fp
    assert "bots" not in data2

    # Khi trạng thái thay đổi -> trả về updated với fingerprint mới
    ops.revision = 5
    resp3 = client.get(f"/admin/api/dashboard/realtime?fp={fp}")
    assert resp3.status_code == 200
    data3 = resp3.json()
    assert data3["status"] == "updated"
    assert data3["fingerprint"] != fp
    assert "bots" in data3


def test_realtime_api_refreshes_breaker_without_reloading_unchanged_bots() -> None:
    """Cầu dao phải cập nhật độc lập với phiên bản điều khiển của bot."""

    class HealthService:
        state = "CLOSED"

        async def load_health_snapshot(self, **arguments: Any) -> dict[str, Any]:
            assert arguments["actor_membership_id"] == MEMBERSHIP
            is_closed = self.state == "CLOSED"
            return {
                "status": "HEALTHY" if is_closed else "HALTED",
                "evaluated_at": arguments["now_utc"].isoformat(),
                "breaker": {"state": self.state, "entry_allowed": is_closed},
            }

    reporting = MockReportingService()
    client = _create_authenticated_client(reporting_service=reporting)
    health = HealthService()
    client.app.state.operational_health_service = health
    full = client.get("/admin/api/dashboard/realtime").json()
    assert full["operations_health"]["breaker"]["state"] == "CLOSED"
    initial_query = reporting.called_query

    health.state = "OPEN"
    response = client.get("/admin/api/dashboard/realtime", params={"fp": full["fingerprint"]})
    assert response.status_code == 200
    delta = response.json()
    assert delta["status"] == "unchanged"
    assert delta["fingerprint"] == full["fingerprint"]
    assert delta["operations_health"]["status"] == "HALTED"
    assert delta["operations_health"]["breaker"] == {"state": "OPEN", "entry_allowed": False}
    assert delta["operations_health"]["evaluated_at"] == delta["server_time"]["iso"]
    assert "bots" not in delta
    assert reporting.called_query is initial_query


def test_bot_detail_realtime_api_delta_fingerprint() -> None:
    """Endpoint bot detail realtime trả về status: unchanged khi khớp fingerprint."""
    client = _create_authenticated_client()

    resp1 = client.get(f"/admin/api/bots/{BOT1_ID}/realtime")
    assert resp1.status_code == 200
    data1 = resp1.json()
    assert data1["status"] == "updated"
    fp = data1.get("fingerprint")
    assert fp is not None

    resp2 = client.get(f"/admin/api/bots/{BOT1_ID}/realtime?fp={fp}")
    assert resp2.status_code == 200
    data2 = resp2.json()
    assert data2["status"] == "unchanged"
    assert data2["fingerprint"] == fp
    assert "metrics" not in data2


def test_bot_detail_fingerprint_changes_when_open_position_count_changes() -> None:
    """Delta polling phải nhận ra có thêm vị thế dù runtime control không đổi."""
    reporting = _OpenPositionReporting()
    client = _create_authenticated_client(reporting_service=reporting)

    first = client.get(f"/admin/api/bots/{BOT1_ID}/realtime")
    assert first.status_code == 200
    first_fingerprint = first.json()["fingerprint"]

    reporting.open_count = 1
    second = client.get(f"/admin/api/bots/{BOT1_ID}/realtime?fp={first_fingerprint}")

    assert second.status_code == 200
    assert second.json()["status"] == "updated"
    assert second.json()["fingerprint"] != first_fingerprint


class _LedgerTradeReporting:
    """Báo cáo bot chỉ có một giao dịch đã đóng trong ledger PAPER."""

    def __init__(self, trade: dict[str, Any]) -> None:
        self.trade = trade
        self.queries: list[Any] = []

    async def get_bot_report(self, query: Any, principal: Principal) -> Any:
        self.queries.append(query)
        trade = self.trade
        return SimpleNamespace(as_dict=lambda: {"trades": [trade]})


class _OpenPositionReporting:
    def __init__(self) -> None:
        self.open_count = 0

    async def count_open_trades(self, principal: Principal, bot_id: UUID) -> int:
        assert principal.workspace_id == WORKSPACE
        assert bot_id == BOT1_ID
        return self.open_count

    async def get_bot_report(self, _query: Any, _principal: Principal) -> Any:
        return SimpleNamespace(as_dict=lambda: {"trades": [], "open_trades": []})


def _ledger_trade(trade_id: Any) -> dict[str, Any]:
    return {
        "trade_id": str(trade_id),
        "bot_id": str(BOT1_ID),
        "symbol": "BTCUSDT",
        "side": "SHORT",
        "quote_asset": "USDT",
        "opened_at": "2026-11-14T08:00:00+00:00",
        "closed_at": "2026-11-14T08:10:00+00:00",
        "gross_pnl": "-40",
        "fee_total": "2",
        "funding_total": "0",
        "slippage_total": "5",
        "net_pnl": "-47",
        "exit_reason": "STOP_LOSS",
        "entry_reason": None,
        "fills": [],
        "lineage": {},
    }


def test_retraining_label_uses_ledger_trade_not_client_values() -> None:
    """Hướng lệnh, PnL và thời gian giữ lệnh lấy từ ledger; số client gửi bị bỏ qua."""
    from uuid import uuid4

    from trading_bot.auth.router import require_csrf

    client = _create_authenticated_client()
    client.app.dependency_overrides[require_csrf] = client.app.dependency_overrides[
        current_identity
    ]
    trade_id = uuid4()
    reporting = _LedgerTradeReporting(_ledger_trade(trade_id))
    client.app.state.bot_reporting_service = reporting
    resp = client.post(
        f"/admin/api/trades/{trade_id}/ingest-negative-sample",
        json={
            "bot_id": str(BOT1_ID),
            "side": "LONG",
            "net_pnl": "999",
            "closed_at": "2026-11-14T08:10:00+00:00",
            "reason": "Trượt giá cao",
        },
    )
    assert resp.status_code == 200, resp.text
    sample = resp.json()["sample"]
    assert sample["trade_id"] == str(trade_id)
    # Kiểm trên giá trị trường, không trên toàn văn bản: UUID ngẫu nhiên và micro giây của
    # created_at có thể tình cờ chứa "999" làm test lỗi ngẫu nhiên.
    assert sample["original_signal"] == "SHORT"
    assert "999" not in {str(value) for value in sample.values()}
    assert "LONG" not in resp.text
    # Cửa sổ báo cáo hẹp quanh gợi ý thời điểm đóng, đúng bot của yêu cầu.
    query = reporting.queries[0]
    assert query.bot_id == BOT1_ID
    assert query.start < datetime(2026, 11, 14, 8, 10, tzinfo=UTC) < query.end


def test_retraining_label_rejects_trade_missing_from_ledger() -> None:
    from uuid import uuid4

    from trading_bot.auth.router import require_csrf

    client = _create_authenticated_client()
    client.app.dependency_overrides[require_csrf] = client.app.dependency_overrides[
        current_identity
    ]
    client.app.state.bot_reporting_service = _LedgerTradeReporting(_ledger_trade(uuid4()))
    resp = client.post(
        f"/admin/api/trades/{uuid4()}/ingest-negative-sample",
        json={"bot_id": str(BOT1_ID), "side": "LONG", "net_pnl": "-10"},
    )
    assert resp.status_code == 404


def test_queue_ai_retraining_alias_endpoint() -> None:
    """Endpoint alias POST /admin/api/trades/{trade_id}/queue-ai-retraining hoạt động chuẩn xác."""
    from uuid import uuid4

    from trading_bot.auth.router import require_csrf

    client = _create_authenticated_client()
    # Thay kiểm CSRF bằng danh tính đã xác thực: test này chỉ kiểm hành vi alias.
    client.app.dependency_overrides[require_csrf] = client.app.dependency_overrides[
        current_identity
    ]
    trade_id = uuid4()
    client.app.state.bot_reporting_service = _LedgerTradeReporting(_ledger_trade(trade_id))
    resp = client.post(
        f"/admin/api/trades/{trade_id}/queue-ai-retraining",
        json={
            "bot_id": str(BOT1_ID),
            "symbol": "BTCUSDT",
            "side": "LONG",
            "reason": "Slippage quá cao",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "success"
    assert "Đã tiếp nhận ca sai lệch" in data["message"]
    assert data["sample"]["trade_id"] == str(trade_id)


def test_queue_ai_retraining_requires_csrf_role_and_bot_id() -> None:
    """Gắn nhãn ca đổi trạng thái: thiếu CSRF, sai vai trò hoặc thiếu bot đều bị chặn."""
    from uuid import uuid4

    from trading_bot.auth.router import require_csrf

    client = _create_authenticated_client()
    url = f"/admin/api/trades/{uuid4()}/queue-ai-retraining"
    payload = {"bot_id": str(BOT1_ID), "symbol": "BTCUSDT", "side": "LONG"}

    without_csrf = client.post(url, json=payload)
    assert without_csrf.status_code != 200

    owner = client.app.dependency_overrides[current_identity]()
    client.app.dependency_overrides[require_csrf] = lambda: owner
    missing_bot = client.post(url, json={"symbol": "BTCUSDT"})
    assert missing_bot.status_code == 422

    operator = AuthIdentity(
        principal=Principal(
            workspace_id=WORKSPACE,
            membership_id=MEMBERSHIP,
            user_id=USER_ID,
            roles=frozenset({Role.OPERATOR}),
            mfa_verified_at=datetime.now(UTC),
        ),
        email="operator@crypidian.test",
    )
    client.app.dependency_overrides[require_csrf] = lambda: operator
    forbidden = client.post(url, json=payload)
    assert forbidden.status_code == 403
