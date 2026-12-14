"""Kiểm thử Tổng quan đọc thay đổi cầu dao PAPER từ PostgreSQL khi danh sách bot giữ nguyên."""

from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pyotp
from playwright.sync_api import Page, expect

from tests.e2e.multibot_runtime_harness import ROOT
from tests.e2e.test_admin_web_workflows import AdminWebHarness

pytest_plugins = ("tests.e2e.browser_fixtures",)

BREAKER_PROBE = """
def dashboard_trip_breaker():
    now = datetime.now(UTC)
    with _connect() as connection, connection.transaction():
        _insert(connection, "circuit_breaker_event", id=uuid4(),
                workspace_id=UUID(STATE["dashboard_workspace_id"]), scope_key="workspace",
                revision=1, state="OPEN", detail_vi="Ngắt mạch PAPER trong kiểm thử.",
                policy_version="ops07b-breaker-v1", tripped_at=now,
                cooldown_until=now + timedelta(minutes=15))
    return {"state": "OPEN"}
PHASES["dashboard_trip_breaker"] = dashboard_trip_breaker
"""


def test_paper_dashboard_refreshes_breaker_with_same_bot_fingerprint(browser_page: Page) -> None:
    harness = AdminWebHarness()
    harness.probe_code = harness.probe_code.replace("\n_main()\n", BREAKER_PROBE + "\n_main()\n")
    try:
        harness.start("admin-web")
        base = f"http://127.0.0.1:{harness.environment['TRADING_BOT_WEB_PORT']}"
        browser_page.route(
            "**/*",
            lambda route: (
                route.continue_() if route.request.url.startswith(base + "/") else route.abort()
            ),
        )
        workspace_slug = "dashboard-breaker-paper"
        email = "dashboard-breaker@example.test"
        password = "Mat khau kiem thu cau dao PAPER 2026!"
        bootstrap = browser_page.request.post(
            f"{base}/api/v1/auth/bootstrap",
            data={
                "workspace_name": "Kiểm thử cầu dao PAPER",
                "workspace_slug": workspace_slug,
                "email": email,
                "password": password,
                "mode": "PAPER",
            },
            headers={"X-Bootstrap-Token": (ROOT / ".secrets/bootstrap_token").read_text()},
        )
        assert bootstrap.status == 201, bootstrap.status
        seed = bootstrap.json()
        totp = pyotp.TOTP(parse_qs(urlparse(seed["mfa_setup_uri"]).query)["secret"][0])
        verified = browser_page.request.post(
            f"{base}/api/v1/auth/bootstrap/verify",
            data={
                "workspace_slug": workspace_slug,
                "email": email,
                "code": totp.at(datetime.now(UTC) - timedelta(seconds=30)),
            },
        )
        assert verified.status == 200, verified.status
        logged_in = browser_page.request.post(
            f"{base}/api/v1/auth/login",
            data={
                "workspace_slug": workspace_slug,
                "email": email,
                "password": password,
                "code": totp.at(datetime.now(UTC)),
            },
        )
        assert logged_in.status == 200, logged_in.status

        realtime = f"{base}/admin/api/dashboard/realtime"
        with browser_page.expect_response(lambda response: response.url == realtime) as initial:
            browser_page.goto(f"{base}/admin")
        first = initial.value.json()
        assert first["operations_health"]["environment"] == "PAPER"
        assert first["operations_health"]["breaker"]["state"] == "CLOSED"
        assert first["operations_health"]["breaker"]["entry_allowed"] is True
        badge = browser_page.locator("#kpi-ops-health")
        expect(badge).to_have_text("Ổn định")

        # Tạm dừng cập nhật để lần đọc tiếp theo quan sát được chuyển đổi.
        toggle = browser_page.locator("#toggle-realtime-btn")
        toggle.click()
        trip = harness.probe(
            "dashboard_trip_breaker", "migrator", dashboard_workspace_id=seed["workspace_id"]
        )
        assert trip["state"] == "OPEN"
        with browser_page.expect_response(
            lambda response: response.url == f"{realtime}?fp={first['fingerprint']}"
        ) as refresh:
            toggle.click()
        second = refresh.value.json()
        assert second["status"] == "unchanged"
        assert second["fingerprint"] == first["fingerprint"]
        assert second["operations_health"]["breaker"]["state"] == "OPEN"
        expect(badge).to_have_text("Đã ngắt mạch")
        expect(browser_page.locator("#kpi-ops-health-sub")).to_have_text("Vào lệnh: Bị chặn")

        # Lỗi đọc phải làm rõ độ mới của ảnh chụp, rồi lượt kế tiếp khôi phục trạng thái.
        browser_page.route(f"{realtime}?fp=*", lambda route: route.fulfill(status=503), times=1)
        expect(badge).to_have_text("Chưa cập nhật", timeout=10_000)
        expect(badge).to_have_text("Đã ngắt mạch", timeout=10_000)
    finally:
        harness.down()
