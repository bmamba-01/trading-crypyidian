"""Kiểm thử trang báo cáo và tệp CSV với ba lệnh PAPER ghi qua sổ giao dịch thật."""

import csv
import json
from datetime import datetime, timedelta
from urllib.parse import urlencode

from playwright.sync_api import Page, expect

from tests.e2e.multibot_runtime_harness import ROOT
from tests.e2e.test_admin_web_workflows import AdminWebHarness
from tests.e2e.test_multibot_reports import NO_COST, PROBE_BOOTSTRAP, TRADES
from trading_bot.auth.cookies import session_cookie_name
from trading_bot.config.settings import AppSettings

pytest_plugins = ("tests.e2e.browser_fixtures",)


def test_paper_report_and_csv_use_three_closed_trades_from_postgres(browser_page: Page) -> None:
    harness = AdminWebHarness()
    try:
        harness.start("admin-web")
        base_url = f"http://127.0.0.1:{harness.environment['TRADING_BOT_WEB_PORT']}"
        browser_page.route(
            "**/*",
            lambda route: (
                route.continue_() if route.request.url.startswith(base_url + "/") else route.abort()
            ),
        )
        harness.state = harness.probe(
            "seed", "migrator", variants={"main": "1", "other": "1"}, fresh_mark_only=True
        )
        harness.probe("genesis")
        harness.probe("candidate_bot_configs", "migrator")
        owner = harness.probe("mb07a_auth_seed", "migrator")["mb07a_sessions"]["owner"]
        browser_page.context.add_cookies(
            [
                {
                    "name": session_cookie_name(AppSettings(app_env="local")),
                    "value": f"{owner['workspace']}:{owner['token']}",
                    "url": base_url,
                    "httpOnly": True,
                    "sameSite": "Strict",
                }
            ]
        )

        workspace = harness.state["workspaces"]["main"]
        bot_id = workspace["bots"]["a"]
        # Hai lệnh có phí/funding và một lệnh hòa vốn, cùng bot và mã giao dịch.
        ledger_state = {
            "workspaces": {"qa": workspace["workspace"]},
            "accounts": {"A": workspace["accounts"]["a"]},
            "bots": {"A": bot_id},
            "trades": [
                dict(TRADES[0], release="h01-v1"),
                dict(TRADES[1], release="h01-v1"),
                dict(TRADES[2], **NO_COST)
                | {"release": "h01-v1", "exit_price": "100", "gross": "0", "closed_offset": 240},
            ],
        }
        probe = (ROOT / "tests/e2e/probes/multibot_reports.py").read_text(encoding="utf-8")
        compose_args = ("run", "--rm", "--no-deps", "-T")
        prepare = harness.compose(
            *compose_args,
            "db-provisioner",
            "python",
            "-c",
            PROBE_BOOTSTRAP,
            stdin=json.dumps({"phase": "prepare", "state": ledger_state, "code": probe}),
        )
        ledger_state["prepared"] = json.loads(prepare.stdout.strip().splitlines()[-1])
        ledger = harness.compose(
            *compose_args,
            "trading-runtime",
            "python",
            "-c",
            PROBE_BOOTSTRAP,
            stdin=json.dumps({"phase": "ledger", "state": ledger_state, "code": probe}),
        )
        seeded = json.loads(ledger.stdout.strip().splitlines()[-1])
        assert seeded["identity"] == "crypidian_trading_runtime"
        start = datetime.fromisoformat(seeded["base"])
        window = urlencode(
            {
                "scope": "bot",
                "bot_id": bot_id,
                "start": start.isoformat(),
                "end": (start + timedelta(minutes=5)).isoformat(),
                "symbol": "BTCUSDT",
            }
        )
        html = browser_page.goto(f"{base_url}/admin/reports?{window}")
        csv_response = browser_page.request.get(f"{base_url}/admin/reports/export.csv?{window}")
        assert html is not None
        assert (html.status, csv_response.status) == (200, 200)
        expect(browser_page.locator(".report-head__meta")).to_contain_text("PAPER")
        expect(browser_page.locator(".report-asset__count")).to_have_text("3 lệnh đã đóng")
        expect(
            browser_page.locator(".report-kpis").get_by_text("33,33%", exact=True)
        ).to_be_visible()
        report_hash = csv_response.headers["x-report-hash"]
        assert len(report_hash) == 64
        expect(
            browser_page.get_by_role("button", name=f"Sao chép mã băm sau lọc {report_hash}")
        ).to_be_visible()

        with browser_page.expect_download() as download_info:
            browser_page.get_by_test_id("export-reports-csv").click()
        download = download_info.value
        assert download.suggested_filename == "crypidian-report-bot.csv"
        with download.path().open(encoding="utf-8-sig", newline="") as csv_file:
            rows = list(csv.DictReader(csv_file))
        assert {row["trade_id"]: row["net_pnl"] for row in rows} == {
            seeded["trades"]["A1"]["trade_id"]: "19.86",
            seeded["trades"]["A2"]["trade_id"]: "-7.86",
            seeded["trades"]["A3"]["trade_id"]: "0",
        }
    finally:
        harness.down()
