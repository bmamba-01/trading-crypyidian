"""E2E trên PostgreSQL/Compose PAPER cho hiển thị quyền và gia hạn phiên nền."""

from playwright.sync_api import Page, expect

from tests.e2e.test_admin_web_workflows import AdminWebHarness
from trading_bot.auth.cookies import session_cookie_name
from trading_bot.config.settings import AppSettings

pytest_plugins = ("tests.e2e.browser_fixtures",)

SESSION_ACTIVITY_PROBE = r"""
def session_activity_timestamp():
    token = STATE["mb07a_sessions"]["owner"]["token"]
    age_seconds = int(STATE.get("age_seconds", 0))
    with _connect() as connection, connection.transaction():
        if age_seconds:
            connection.execute(
                "UPDATE session SET last_seen_at = clock_timestamp() - (%s * interval '1 second') "
                "WHERE token_hash = %s",
                (age_seconds, _hash(token)),
            )
        row = connection.execute(
            "SELECT last_seen_at FROM session WHERE token_hash = %s", (_hash(token),)
        ).fetchone()
    return row[0].isoformat()

PHASES["session_activity_timestamp"] = session_activity_timestamp
"""


def _install_session(browser_page: Page, base_url: str, session: dict[str, str]) -> None:
    browser_page.context.clear_cookies()
    browser_page.context.add_cookies(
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


def test_admin_security_p2_permissions_and_passive_reads_on_paper(browser_page: Page) -> None:
    harness = AdminWebHarness()
    marker = "\n_main()\n"
    assert marker in harness.probe_code
    harness.probe_code = harness.probe_code.replace(marker, "\n" + SESSION_ACTIVITY_PROBE + marker)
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
        harness.state |= harness.probe("mb07a_auth_seed", "migrator")
        owner = harness.state["mb07a_sessions"]["owner"]
        strategy_admin = harness.state["mb07a_sessions"]["strategy_admin"]
        operator = harness.state["mb07a_sessions"]["operator"]
        bot_id = harness.state["workspaces"]["main"]["bots"]["a"]

        _install_session(browser_page, base_url, owner)
        harness.probe("session_activity_timestamp", "migrator", age_seconds=61)
        before = harness.probe("session_activity_timestamp", "migrator")
        passive = browser_page.request.get(
            f"{base_url}/admin/api/dashboard/realtime",
            headers={"X-Crypidian-Background": "1"},
        )
        assert passive.status == 200, passive.text()
        assert harness.probe("session_activity_timestamp", "migrator") == before
        active = browser_page.request.get(f"{base_url}/admin/api/dashboard/realtime")
        assert active.status == 200, active.text()
        after = harness.probe("session_activity_timestamp", "migrator")
        assert after > before

        _install_session(browser_page, base_url, strategy_admin)
        page = browser_page.goto(f"{base_url}/admin", wait_until="networkidle")
        assert page is not None
        assert page.status == 200
        expect(browser_page.get_by_role("navigation", name="Điều hướng chính")).to_be_visible()
        expect(browser_page.locator('a[href="/admin/flatten"]')).to_have_count(0)
        expect(browser_page.locator('a[href="/admin/backtests"]')).to_have_count(0)
        expect(browser_page.locator('a[href="/admin/settings"]')).to_have_count(1)
        detail = browser_page.goto(f"{base_url}/admin/bots/{bot_id}", wait_until="networkidle")
        assert detail is not None
        assert detail.status == 200
        expect(browser_page.locator(f'form[action="/admin/bots/{bot_id}/pause"]')).to_have_count(0)
        expect(browser_page.locator(f'form[action="/admin/bots/{bot_id}/resume"]')).to_have_count(0)

        _install_session(browser_page, base_url, operator)
        detail = browser_page.goto(f"{base_url}/admin/bots/{bot_id}", wait_until="networkidle")
        assert detail is not None
        assert detail.status == 200
        expect(browser_page.locator(f'form[action="/admin/bots/{bot_id}/pause"]')).to_have_count(1)
        expect(browser_page.locator(f'form[action="/admin/bots/{bot_id}/resume"]')).to_have_count(1)
    finally:
        harness.down()
