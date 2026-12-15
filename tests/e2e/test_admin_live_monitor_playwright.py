"""E2E LIVE-MON (CRY-429): màn hình theo dõi bot trực tiếp trên Compose + PostgreSQL thật.

Kiểm: SSE đẩy sự kiện PAPER mới lên trang trong vài giây, quyền theo workspace/grant (bot của
workspace khác và người không có grant không thấy gì), fallback poll khi luồng SSE bị chặn,
không gọi ra ngoài và không tràn ngang ở màn hình hẹp.
"""

import csv
import io
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.test_admin_web_workflows import (
    _OVERFLOW_DIAGNOSTIC_JS,
    AdminWebHarness,
)
from trading_bot.auth.cookies import session_cookie_name
from trading_bot.config.settings import AppSettings

pytest_plugins = ("tests.e2e.browser_fixtures",)

# Độ trễ tối đa chấp nhận từ lúc ledger ghi sự kiện tới khi trang hiển thị (SSE tick 1,5 s).
MAX_UPDATE_SECONDS = 8.0

LIVE_MONITOR_PROBE = """
async def live_monitor_seed():
    from trading_bot.app import _default_supervisor

    def seed_supervisor(**kwargs):
        supervisor = _default_supervisor(**kwargs)

        async def wait_for_stop():
            await supervisor._stopping.wait()

        supervisor.run = wait_for_stop
        return supervisor

    async with runtime_app(tick=20, supervisor_factory=seed_supervisor) as app:
        closed_entry = await entry(app, "b", 0, 1,
            at=datetime.now(UTC) - timedelta(minutes=10))
        closed_fill = await fill(app, "b", closed_entry)
        assert closed_fill["trade_id"], closed_fill
        await stop_out(app, "b", closed_entry, closed_fill["trade_id"])
        opened_entry = await entry(app, "a", 0, 1,
            at=datetime.now(UTC) - timedelta(minutes=10))
        opened_fill = await fill(app, "a", opened_entry)
        assert opened_fill["trade_id"], opened_fill
    async with runtime_app("other", tick=20, supervisor_factory=seed_supervisor) as app:
        other_at = datetime.now(UTC) - timedelta(minutes=10)
        other_closed_entry = await entry(app, "b", 0, 1, name="other", at=other_at)
        other_closed_fill = await fill(app, "b", other_closed_entry, name="other")
        assert other_closed_fill["trade_id"], other_closed_fill
        await stop_out(
            app, "b", other_closed_entry, other_closed_fill["trade_id"], name="other"
        )
        other_opened_entry = await entry(
            app, "a", 0, 1, name="other", at=datetime.now(UTC) - timedelta(minutes=10)
        )
        other_opened_fill = await fill(app, "a", other_opened_entry, name="other")
        assert other_opened_fill["trade_id"], other_opened_fill
    return {"live_submitted": opened_entry, "live_trade_id": opened_fill["trade_id"],
        "live_closed_trade_id": closed_fill["trade_id"],
        "live_other_submitted": other_opened_entry,
        "live_other_trade_id": other_opened_fill["trade_id"],
        "live_other_closed_trade_id": other_closed_fill["trade_id"]}
PHASES["live_monitor_seed"] = live_monitor_seed

async def live_monitor_close():
    async with runtime_app(tick=20) as app:
        result = await stop_out(app, "a", STATE["live_submitted"], STATE["live_trade_id"])
    assert result["closed"], result
    return {"live_close": result}
PHASES["live_monitor_close"] = live_monitor_close

def live_monitor_telemetry():
    workspace = UUID(_ws("main")["workspace"])
    available = STATE["bars_available"]
    with _connect() as connection, connection.transaction():
        # Cô lập nến của fixture khỏi ảnh chụp cho tới khi phép đo kết thúc.
        connection.execute("ALTER TABLE market_bar DISABLE TRIGGER market_bar_immutable")
        cursor = connection.execute(
            "UPDATE market_bar SET is_closed = %s WHERE workspace_id = %s",
            (available, workspace),
        )
        assert cursor.rowcount > 0
        connection.execute("ALTER TABLE market_bar ENABLE TRIGGER market_bar_immutable")
        if not available:
            overdue_at = datetime.now(UTC) - timedelta(minutes=3)
            _insert(
                connection, "outbox_event", id=uuid4(), workspace_id=workspace,
                event_type="test.live_monitor.delayed", aggregate_type="test",
                aggregate_id=workspace, occurred_at=overdue_at, available_at=overdue_at,
                correlation_id=uuid4(), idempotency_key="live-monitor-delayed",
                schema_version=1, payload=Jsonb({}), status="PENDING", attempts=0,
            )
    return {}
PHASES["live_monitor_telemetry"] = live_monitor_telemetry


def live_monitor_cursor_burst():
    workspace = UUID(_ws("main")["workspace"])
    intent = UUID(STATE["live_submitted"]["intent_id"])
    with _connect() as connection, connection.transaction():
        at = STATE.get("cursor_burst_at")
        if at is None:
            at = connection.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
        numbers = [1] if STATE.get("cursor_burst_late") else range(2, 223)
        with connection.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO outbox_event (id, workspace_id, event_type, aggregate_type, "
                "aggregate_id, occurred_at, available_at, created_at, correlation_id, "
                "idempotency_key, schema_version, payload, status, attempts) "
                "VALUES (%s, %s, 'paper.order_intent.expired', 'order_intent', %s, %s, %s, "
                "%s, %s, %s, 1, '{}'::jsonb, 'DELIVERED', 0)",
                [(UUID(int=n), workspace, intent, at, at, at, uuid4(), f"cursor-test-{n}")
                 for n in numbers],
            )
        if STATE.get("cursor_burst_late"):
            # Hàng mới ở nguồn thưa cũng mang thời điểm trước mốc đọc của nguồn đó.
            result = connection.execute(
                "INSERT INTO position_event (id, workspace_id, bot_id, account_id, mode, "
                "intent_id, event_key, event_type, quantity, occurred_at, payload, lineage, "
                "created_at) SELECT %s, workspace_id, bot_id, account_id, mode, intent_id, "
                "'cursor-test-delayed-close', event_type, quantity, occurred_at, payload, "
                "lineage, %s FROM position_event WHERE workspace_id = %s AND intent_id = %s "
                "AND event_type = 'CLOSED'",
                (UUID(int=700), at, workspace, intent),
            )
            assert result.rowcount == 1
    return {"cursor_burst_at": at}
PHASES["live_monitor_cursor_burst"] = live_monitor_cursor_burst
"""


def _session_cookie(page: Page, base_url: str, session: dict[str, str]) -> None:
    page.context.add_cookies(
        [
            {
                "name": session_cookie_name(AppSettings(app_env="local")),
                "value": f"{session['workspace']}:{session['token']}",
                "url": base_url,
                "httpOnly": True,
                "sameSite": "Strict",
            }
        ]
    )


@pytest.mark.parametrize("viewport", [(390, 844), (800, 900), (1280, 800)])
def test_live_monitor_streams_paper_events_scoped_and_responsive(
    browser_page: Page, viewport: tuple[int, int], tmp_path: Path
) -> None:
    browser_page.set_viewport_size({"width": viewport[0], "height": viewport[1]})
    harness = AdminWebHarness()
    harness.probe_code = harness.probe_code.replace(
        "\n_main()\n", LIVE_MONITOR_PROBE + "\n_main()\n"
    )
    try:
        harness.start("admin-web")
        base_url = f"http://127.0.0.1:{harness.environment['TRADING_BOT_WEB_PORT']}"
        external_requests: list[str] = []
        browser_page.route(
            "**/*",
            lambda route: (
                route.continue_() if route.request.url.startswith(base_url + "/") else route.abort()
            ),
        )
        browser_page.on(
            "request",
            lambda request: (
                external_requests.append(request.url)
                if not request.url.startswith(base_url + "/")
                else None
            ),
        )
        harness.state = harness.probe(
            "seed", "migrator", variants={"main": "1", "other": "1"}, fresh_mark_only=True
        )
        harness.probe("genesis")
        harness.state |= harness.probe("live_monitor_seed")
        harness.state |= harness.probe("mb07a_auth_seed", "migrator")
        bots = harness.state["workspaces"]["main"]["bots"]
        foreign_bot = harness.state["workspaces"]["other"]["bots"]["a"]
        owner = harness.state["mb07a_sessions"]["owner"]
        _session_cookie(browser_page, base_url, owner)

        # --- API poll dự phòng: phạm vi workspace + nội dung sự kiện/trạng thái ---------------
        snapshot = browser_page.request.get(
            f"{base_url}/admin/api/live/snapshot?bot={bots['a']}&bot={bots['b']}&bot={foreign_bot}"
        )
        assert snapshot.status == 200, snapshot.text()
        assert snapshot.headers["cache-control"] == "no-store"
        payload = snapshot.json()
        assert payload["bot_ids"] == [bots["a"], bots["b"]]
        kinds = {event["kind"] for event in payload["events"]}
        assert {"RESERVATION", "ORDER_ACCEPTED", "ENTRY_FILL", "POSITION_CLOSED"} <= kinds, kinds
        assert all(event["bot_id"] in {bots["a"], bots["b"]} for event in payload["events"])
        closed = [event for event in payload["events"] if event["kind"] == "POSITION_CLOSED"]
        assert closed[0]["bot_id"] == bots["b"]
        assert closed[0]["metrics"]["exit_reason"] == "STOP_LOSS"
        assert closed[0]["severity"] == "alert"
        assert closed[0]["metrics"]["net_pnl"] is not None
        state = payload["state"]
        (position,) = state["positions"]
        assert position["trade_id"] == harness.state["live_trade_id"]
        assert position["stop_price"] is not None
        assert position["mark_source"] == "BAR_CLOSE_1M"
        assert position["hold_seconds"] > 0
        assert {bot["id"] for bot in state["bots"]} == {bots["a"], bots["b"]}
        assert all(bot["equity"]["equity"] is not None for bot in state["bots"])
        assert set(state["health"]) >= {"feed", "mark", "clock", "outbox", "breaker"}
        assert "entry_allowed" not in state["health"]["breaker"]
        assert "consecutive_api_errors" in state["health"]["breaker"]["unknown_fields"]
        assert "secret" not in snapshot.text().lower()

        # Cùng một kỳ PAPER trên hai workspace: report/CSV chỉ đọc dữ liệu của bot được chọn.
        report_window = {
            "start": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
            "end": (datetime.now(UTC) + timedelta(minutes=1)).isoformat(),
        }
        report_base = f"{base_url}/api/v1/reports"
        main_closed_id = harness.state["live_closed_trade_id"]
        main_report = browser_page.request.get(
            report_base,
            params={**report_window, "scope": "bot", "bot_id": bots["b"]},
        )
        assert main_report.status == 200, main_report.text()
        assert main_report.headers.get("cache-control") == "no-store"
        main_report_data = main_report.json()["report"]
        assert main_report_data["workspace_id"] == harness.state["workspaces"]["main"]["workspace"]
        assert main_report_data["bot_id"] == bots["b"]
        assert {row["trade_id"] for row in main_report_data["trades"]} == {main_closed_id}
        assert {row["bot_id"] for row in main_report_data["trades"]} == {bots["b"]}
        assert main_report_data["lineage"]["settings_version_ids"]

        foreign_report = browser_page.request.get(
            report_base,
            params={**report_window, "scope": "bot", "bot_id": foreign_bot},
        )
        assert foreign_report.status == 404, foreign_report.text()
        assert foreign_report.json()["detail"]["code"] == "REPORT_NOT_FOUND"

        csv_response = browser_page.request.get(
            f"{base_url}/admin/reports/export.csv",
            params={**report_window, "scope": "bot", "bot_id": bots["b"]},
        )
        assert csv_response.status == 200, csv_response.text()
        assert csv_response.headers.get("cache-control") == "no-store"
        assert csv_response.headers.get("x-report-bot-id") == bots["b"]
        csv_rows = list(csv.DictReader(io.StringIO(csv_response.text())))
        assert {row["trade_id"] for row in csv_rows} == {main_closed_id}
        assert {row["bot_id"] for row in csv_rows} == {bots["b"]}
        assert harness.state["live_other_closed_trade_id"] not in csv_response.text()

        other_owner = harness.state["mb07a_sessions"]["other_owner"]
        other_cookie = (
            f"{session_cookie_name(AppSettings(app_env='local'))}="
            f"{other_owner['workspace']}:{other_owner['token']}"
        )
        other_bot_b = harness.state["workspaces"]["other"]["bots"]["b"]
        main_bot_a = bots["a"]
        other_snapshot = browser_page.request.get(
            f"{base_url}/admin/api/live/snapshot?bot={main_bot_a}&bot={other_bot_b}",
            headers={"Cookie": other_cookie},
        )
        assert other_snapshot.status == 200, other_snapshot.text()
        assert set(other_snapshot.json()["bot_ids"]) == {other_bot_b}
        assert all(event["bot_id"] == other_bot_b for event in other_snapshot.json()["events"])
        other_report = browser_page.request.get(
            report_base,
            params={
                **report_window,
                "scope": "bot",
                "bot_id": other_bot_b,
            },
            headers={"Cookie": other_cookie},
        )
        assert other_report.status == 200, other_report.text()
        other_report_data = other_report.json()["report"]
        assert (
            other_report_data["workspace_id"] == harness.state["workspaces"]["other"]["workspace"]
        )
        assert other_report_data["bot_id"] == other_bot_b
        assert {row["trade_id"] for row in other_report_data["trades"]} == {
            harness.state["live_other_closed_trade_id"]
        }

        # Chart giữ bot/workspace đã chọn; ID của workspace khác không làm đổi scope.
        chart_url = f"{base_url}/admin/chart?bot_id={bots['b']}&symbol=BTCUSDT&timeframe=1m"
        chart_page_response = browser_page.goto(chart_url, wait_until="domcontentloaded")
        assert chart_page_response is not None
        assert chart_page_response.status == 200
        chart_options = browser_page.locator("#mc-bot option").evaluate_all(
            "nodes => nodes.map(option => option.value)"
        )
        assert set(chart_options) == set(bots.values()), chart_options
        expect(browser_page.locator("#market-chart")).to_have_attribute("data-bot-id", bots["b"])
        chart_overview = browser_page.request.get(
            f"{base_url}/admin/api/chart/overview",
            params={"bot_id": bots["b"], "symbol": "BTCUSDT", "timeframe": "1m"},
        )
        assert chart_overview.status == 200, chart_overview.text()
        assert chart_overview.headers.get("cache-control") == "no-store"
        assert chart_overview.json()["symbol"] == "BTCUSDT"
        foreign_chart = browser_page.request.get(
            f"{base_url}/admin/api/chart/overview",
            params={"bot_id": foreign_bot, "symbol": "BTCUSDT", "timeframe": "1m"},
        )
        assert foreign_chart.status == 404, foreign_chart.text()

        browser_page.goto("about:blank")
        _session_cookie(browser_page, base_url, other_owner)
        other_chart_url = f"{base_url}/admin/chart?bot_id={other_bot_b}&symbol=BTCUSDT&timeframe=1m"
        other_chart_response = browser_page.goto(other_chart_url, wait_until="domcontentloaded")
        assert other_chart_response is not None
        assert other_chart_response.status == 200
        other_chart_options = browser_page.locator("#mc-bot option").evaluate_all(
            "nodes => nodes.map(option => option.value)"
        )
        other_bots = harness.state["workspaces"]["other"]["bots"]
        assert set(other_chart_options) == set(other_bots.values()), other_chart_options
        expect(browser_page.locator("#market-chart")).to_have_attribute("data-bot-id", other_bot_b)
        foreign_chart_page = browser_page.goto(
            f"{base_url}/admin/chart?bot_id={main_bot_a}&symbol=BTCUSDT&timeframe=1m",
            wait_until="domcontentloaded",
        )
        assert foreign_chart_page is not None
        assert foreign_chart_page.status == 404

        browser_page.goto("about:blank")
        _session_cookie(browser_page, base_url, owner)

        # Thành viên không có grant bot (analyst_reviewer) không thấy bot nào.
        analyst = harness.state["mb07a_sessions"]["analyst_reviewer"]
        denied = browser_page.request.get(
            f"{base_url}/admin/api/live/snapshot?bot={bots['a']}",
            headers={
                "Cookie": f"{session_cookie_name(AppSettings(app_env='local'))}="
                f"{analyst['workspace']}:{analyst['token']}"
            },
        )
        assert denied.status == 200, denied.text()
        assert denied.json()["bot_ids"] == []
        assert denied.json()["events"] == []
        assert denied.json()["state"]["health"]["outbox"]["lag_seconds"] is None

        # --- Trang Live nhận dữ liệu qua SSE -------------------------------------------------
        browser_page.goto(
            f"{base_url}/admin/live?bot={bots['a']}&bot={bots['b']}", wait_until="domcontentloaded"
        )
        connection = browser_page.locator("[data-live-connection]")
        expect(connection).to_have_attribute("data-state", "sse", timeout=15_000)
        feed = browser_page.locator("[data-live-feed]")
        expect(feed.locator('[data-kind="POSITION_CLOSED"]')).to_have_count(1)
        row = browser_page.locator(f'[data-trade-id="{harness.state["live_trade_id"]}"]')
        expect(row).to_be_visible()
        bot_grid = browser_page.locator("[data-live-bots]")
        expect(bot_grid).to_have_attribute("role", "list")
        bot_cards = bot_grid.locator("[data-bot-row]")
        expect(bot_cards).to_have_count(2)
        first_bot = bot_cards.first
        expect(first_bot).to_have_attribute("role", "listitem")
        expect(first_bot.locator("a[href^='/admin/bots/']")).to_be_visible()
        for label in ("Vào lệnh", "Vị thế", "Vốn", "DD", "Hôm nay", "Nhịp runtime"):
            expect(first_bot).to_contain_text(label)
        columns = bot_grid.evaluate(
            "(node) => getComputedStyle(node).gridTemplateColumns.trim().split(/\\s+/).length"
        )
        expected_columns = 1 if viewport[0] < 640 else 2 if viewport[0] < 1200 else 4
        assert columns == expected_columns, (columns, expected_columns, viewport)
        expect(browser_page.locator(f'[data-bot-row="{bots["a"]}"]')).to_be_visible()
        expect(browser_page.locator("[data-live-kill]")).to_contain_text("Đang hoạt động")
        expect(browser_page.locator("[data-live-equity-value]")).not_to_have_text("Chưa đủ dữ liệu")

        # Hai trạng thái cổng đến từ điều khiển runtime, kể cả khi đánh giá sức khỏe thiếu dữ liệu.
        bot_a = bot_grid.locator(f'[data-bot-row="{bots["a"]}"]')
        bot_b = bot_grid.locator(f'[data-bot-row="{bots["b"]}"]')
        entry_a = bot_a.locator(".live-mon__bot-metric--entry dd")
        entry_b = bot_b.locator(".live-mon__bot-metric--entry dd")
        runtime_a = browser_page.request.get(f"{base_url}/api/v1/bots/{bots['a']}/runtime")
        assert runtime_a.ok, runtime_a.text()
        assert runtime_a.json()["bot"]["entry_allowed"] is True, runtime_a.text()
        expect(entry_a).to_have_text("Cho phép")
        csrf = browser_page.locator(
            'form[action="/admin/logout"] [name="csrf_token"]'
        ).input_value()
        pause = browser_page.request.post(
            f"{base_url}/api/v1/bots/{bots['b']}/runtime/pause",
            headers={"X-CSRF-Token": csrf},
            data={"reason": "Kiểm thử màn hình Live chỉ đọc"},
        )
        assert pause.ok, pause.text()
        runtime_b = browser_page.request.get(f"{base_url}/api/v1/bots/{bots['b']}/runtime")
        assert runtime_b.ok, runtime_b.text()
        assert runtime_b.json()["bot"]["entry_allowed"] is False, runtime_b.text()
        # Mở lại SSE để chụp điều khiển mới ngay thay vì chờ nhịp xác thực lại.
        browser_page.reload(wait_until="domcontentloaded")
        expect(connection).to_have_attribute("data-state", "sse", timeout=15_000)
        expect(entry_b).to_contain_text("Chặn")

        # Vị thế đang mở mất giá tham chiếu và outbox có sự kiện quá trễ trong DB thật.
        harness.probe("live_monitor_telemetry", "migrator", bars_available=False)
        unknown = browser_page.request.get(
            f"{base_url}/admin/api/live/snapshot?bot={bots['a']}&bot={bots['b']}"
        )
        assert unknown.ok, unknown.text()
        incomplete = unknown.json()["state"]
        assert incomplete["health"]["feed"]["age_seconds"] is None
        assert incomplete["health"]["breaker"]["state"] == "OPEN"
        assert "OUTBOX_QUEUE_LAG" in incomplete["health"]["breaker"]["reasons"]
        assert "feed_age_seconds" in incomplete["health"]["breaker"]["unknown_fields"]
        assert "drawdown_pct" in incomplete["health"]["breaker"]["unknown_fields"]
        assert incomplete["positions"][0]["mark_price"] is None
        assert incomplete["equity"]["equity"] is None
        assert incomplete["equity"]["drawdown_pct"] is None
        expect(browser_page.locator("[data-live-feed-age]")).to_have_text("Chưa có nến")
        expect(browser_page.locator("[data-live-equity-value]")).to_have_text("Chưa đủ dữ liệu")
        expect(browser_page.locator("[data-live-dd]")).to_have_text("Chưa đủ dữ liệu")
        expect(row).to_contain_text("Chưa đo khoảng cách")
        expect(row).not_to_have_class(re.compile(r"\blive-mon__row--danger\b"))
        breaker = browser_page.locator("[data-live-breaker]")
        expect(breaker).to_have_attribute("data-status", "stale")
        expect(breaker).to_contain_text("Outbox chờ quá lâu")
        expect(breaker).to_contain_text("Chưa đủ dữ liệu")
        expect(breaker).not_to_contain_text("cho phép vào lệnh")
        expect(entry_a).to_have_text("Cho phép")
        expect(entry_b).to_contain_text("Chặn")
        harness.probe("live_monitor_telemetry", "migrator", bars_available=True)

        # --- Sự kiện PAPER mới: chạm SL → trang cập nhật trong vài giây ------------------------
        harness.state |= harness.probe("live_monitor_close")
        written_at = time.monotonic()
        expect(feed.locator('[data-kind="POSITION_CLOSED"]')).to_have_count(
            2, timeout=int(MAX_UPDATE_SECONDS * 1000)
        )
        latency = time.monotonic() - written_at
        assert latency <= MAX_UPDATE_SECONDS, latency
        newest = feed.locator('[data-kind="POSITION_CLOSED"]').first
        expect(newest).to_have_attribute("data-severity", "alert")
        expect(newest).to_have_class("live-mon__event live-mon__event--alert is-new")
        expect(browser_page.locator("[data-live-alerts]")).to_contain_text("Dừng lỗ")
        expect(row).to_have_count(0, timeout=int(MAX_UPDATE_SECONDS * 1000))
        expect(browser_page.locator("[data-live-pos-count]")).to_have_text("0")

        # Bộ lọc "tín hiệu bị bỏ" và âm thanh là tùy chọn của người xem, không gửi gì lên server.
        browser_page.get_by_label("Hiện tín hiệu bị bỏ").uncheck()
        assert browser_page.evaluate(
            "[...document.querySelectorAll('[data-severity=\"muted\"]')].every((e) => e.hidden)"
        )
        browser_page.get_by_label("Hiện tín hiệu bị bỏ").check()
        sound_toggle = browser_page.locator("[data-live-sound]")
        sound_toggle.check()
        assert sound_toggle.is_checked()
        sound_toggle.uncheck()
        assert not sound_toggle.is_checked()

        # Mở hộp chọn bot & kiểm tra layout checkbox/badge không bị kéo giãn hoặc ép dọc
        picker = browser_page.locator("details.live-mon__picker")
        picker.locator("summary").click()
        expect(picker).to_have_attribute("open", "")
        picker_boxes = picker.evaluate(
            """(node) => [...node.querySelectorAll('.live-mon__bot-option')].map((opt) => {
              const cb = opt.querySelector('input[type="checkbox"]');
              const badge = opt.querySelector('.badge');
              const cRect = cb ? cb.getBoundingClientRect() : null;
              const bRect = badge ? badge.getBoundingClientRect() : null;
              return {
                cbWidth: cRect ? cRect.width : 0,
                cbHeight: cRect ? cRect.height : 0,
                badgeHeight: bRect ? bRect.height : 0,
              };
            })"""
        )
        assert picker_boxes
        for item in picker_boxes:
            assert 10 <= item["cbWidth"] <= 28, item
            assert 10 <= item["cbHeight"] <= 28, item
            assert item["badgeHeight"] <= 36, item

        # Kiểm tra tham số since trên /admin/api/live/snapshot
        since_resp = browser_page.request.get(
            f"{base_url}/admin/api/live/snapshot?bot={bots['a']}&since={payload['cursor']}"
        )
        assert since_resp.status == 200, since_resp.text()

        # Bỏ chọn bot b và nhấn nút lọc -> trang chỉ theo dõi 1 bot a
        picker.locator(f'input[type="checkbox"][value="{bots["b"]}"]').uncheck()
        picker.get_by_role("button", name="Áp dụng bộ lọc bot").click()
        browser_page.wait_for_url(f"**/*bot={bots['a']}*")
        expect(browser_page.locator("[data-live-connection]")).to_have_attribute(
            "data-state", "sse", timeout=15_000
        )
        expect(browser_page.locator("[data-live-bots] [data-bot-row]")).to_have_count(1)
        expect(browser_page.locator(f'[data-bot-row="{bots["a"]}"]')).to_be_visible()

        # Mở lại đủ 2 bot để kiểm tra fallback poll phía dưới
        browser_page.goto(
            f"{base_url}/admin/live?bot={bots['a']}&bot={bots['b']}", wait_until="domcontentloaded"
        )
        expect(browser_page.locator("[data-live-connection]")).to_have_attribute(
            "data-state", "sse", timeout=15_000
        )

        assert browser_page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (
            browser_page.evaluate(_OVERFLOW_DIAGNOSTIC_JS)
        )
        browser_page.screenshot(
            path=str(tmp_path / f"cry429-live-monitor-grid-{viewport[0]}.png"), full_page=True
        )

        # --- Fallback poll khi proxy/trình duyệt chặn SSE -------------------------------------
        browser_page.route("**/admin/api/live/stream*", lambda route: route.abort())
        browser_page.reload(wait_until="domcontentloaded")
        expect(connection).to_have_attribute("data-state", "poll", timeout=20_000)
        expect(feed.locator('[data-kind="POSITION_CLOSED"]')).to_have_count(2)
        expect(browser_page.locator("[data-live-pos-count]")).to_have_text("0")
        assert external_requests == []
    finally:
        harness.down()


def test_live_cursor_drains_ties_and_recovers_late_events_through_poll(
    browser_page: Page,
) -> None:
    harness = AdminWebHarness()
    harness.probe_code = harness.probe_code.replace(
        "\n_main()\n", LIVE_MONITOR_PROBE + "\n_main()\n"
    )
    try:
        harness.start("admin-web")
        base_url = f"http://127.0.0.1:{harness.environment['TRADING_BOT_WEB_PORT']}"
        harness.state = harness.probe(
            "seed", "migrator", variants={"main": "1", "other": "1"}, fresh_mark_only=True
        )
        harness.probe("genesis")
        harness.state |= harness.probe("live_monitor_seed")
        harness.state |= harness.probe("mb07a_auth_seed", "migrator")
        bot = harness.state["workspaces"]["main"]["bots"]["a"]
        _session_cookie(browser_page, base_url, harness.state["mb07a_sessions"]["owner"])
        snapshot_url = f"{base_url}/admin/api/live/snapshot?bot={bot}"
        connection = browser_page.locator("[data-live-connection]")
        expired = browser_page.locator('[data-live-feed] [data-kind="ORDER_EXPIRED"]')
        browser_page.add_init_script("""window.EventSource = class extends EventSource {
            constructor(...args) { super(...args); window.liveTestSource = this; }
        };""")
        with browser_page.expect_request("**/admin/api/live/stream*") as opening:
            browser_page.goto(f"{base_url}/admin/live?bot={bot}", wait_until="domcontentloaded")
        assert "background=1" in opening.value.url
        expect(connection).to_have_attribute("data-state", "sse", timeout=15_000)
        expect(browser_page.locator("[data-live-monitor]")).to_have_attribute(
            "data-state-at", re.compile(r"^20"), timeout=15_000
        )
        initial = browser_page.request.get(snapshot_url)
        assert initial.ok, initial.text()
        harness.state |= harness.probe("live_monitor_cursor_burst", "migrator")
        harness.probe("live_monitor_close")
        page_one = browser_page.request.get(
            snapshot_url, params={"since": initial.json()["cursor"]}
        )
        assert page_one.ok, page_one.text()
        first = page_one.json()
        first_burst = [event["id"] for event in first["events"] if event["kind"] == "ORDER_EXPIRED"]
        assert first_burst == [f"expired:{UUID(int=n)}" for n in range(2, 202)]
        assert any(event["kind"] == "POSITION_CLOSED" for event in first["events"])

        # Kiểm tra đường kết nối lại SSE với since cũ và con trỏ mới trong Last-Event-ID.
        resumed = browser_page.evaluate(
            r"""async ({bot, since, lastId}) => {
                const url = '/admin/api/live/stream?' + new URLSearchParams({bot, since});
                const response = await fetch(url, {headers: {'Last-Event-ID': lastId}});
                if (!response.ok) return {status: response.status};
                const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
                let buffer = '';
                try {
                    while (true) {
                        const {value, done} = await reader.read();
                        if (done) return {status: response.status};
                        buffer += value;
                        const blocks = buffer.replaceAll('\r', '').split('\n\n');
                        for (const block of blocks.slice(0, -1)) {
                            const lines = block.split('\n');
                            if (lines.includes('event: events')) {
                                return JSON.parse(lines.find(line => line.startsWith('data: '))
                                                       .slice(6));
                            }
                        }
                    }
                } finally { await reader.cancel(); }
            }""",
            {"bot": bot, "since": initial.json()["cursor"], "lastId": first["cursor"]},
        )
        assert [event["id"] for event in resumed.get("events", []) if not event["rechecked"]] == [
            f"expired:{UUID(int=n)}" for n in range(202, 223)
        ]
        expect(expired).to_have_count(221, timeout=15_000)
        closed = browser_page.locator('[data-live-feed] [data-kind="POSITION_CLOSED"]')
        expect(closed).to_have_count(1)

        # Ép rời SSE đang hoạt động để poll tiếp tục từ con trỏ cuối, rồi ghi hàng đến trễ.
        browser_page.route("**/admin/api/live/stream*", lambda route: route.abort())
        with browser_page.expect_request("**/admin/api/live/snapshot*") as fallback:
            browser_page.evaluate("""() => {
                const active = window.liveTestSource;
                for (let i = 0; i < 3; i++) active.dispatchEvent(new Event('error'));
            }""")
        assert fallback.value.headers["x-crypidian-background"] == "1"
        expect(connection).to_have_attribute("data-state", "poll", timeout=15_000)
        harness.probe("live_monitor_cursor_burst", "migrator", cursor_burst_late=True)
        delayed_close = browser_page.locator(f'[data-event-id="position:{UUID(int=700)}"]')
        expect(delayed_close).to_have_class(
            "live-mon__event live-mon__event--alert is-new", timeout=int(MAX_UPDATE_SECONDS * 1000)
        )
        expect(expired).to_have_count(222, timeout=45_000)
        ids = expired.evaluate_all("nodes => nodes.map(node => node.dataset.eventId)")
        assert ids == [f"expired:{UUID(int=n)}" for n in range(222, 0, -1)]
    finally:
        harness.down()
