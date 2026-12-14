"""Bộ điều phối regression test theo từng miền chức năng của Crypidian.

Cho phép chạy nhanh toàn bộ unit test + Playwright E2E liên quan khi sửa một tính năng,
hoặc chạy trọn bộ regression (`--all`) để phát hiện sớm lỗi chéo giữa các màn hình/module.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True, slots=True)
class RegressionSuite:
    """Định nghĩa một nhóm regression test theo miền chức năng."""

    name: str
    description: str
    unit_tests: tuple[str, ...]
    e2e_tests: tuple[str, ...]
    requires_compose: bool = False


SUITES: dict[str, RegressionSuite] = {
    "admin_ui": RegressionSuite(
        name="admin_ui",
        description="Trang Admin HTML, tham số, phân trang, dashboard, bots, calendar, live.",
        unit_tests=(
            "tests/unit/test_admin_all_pages_param_matrix.py",
            "tests/unit/test_admin_web_views.py",
            "tests/unit/test_admin_bot_pages_ui_kit.py",
            "tests/unit/test_admin_session_redirect.py",
            "tests/unit/test_admin_list_pagination.py",
            "tests/unit/test_ck10_economic_calendar.py",
            "tests/unit/test_live_monitor_domain.py",
            "tests/unit/test_live_monitor_service.py",
        ),
        e2e_tests=(
            "tests/e2e/test_admin_dashboard_playwright.py",
            "tests/e2e/test_admin_live_monitor_playwright.py",
            "tests/e2e/test_ck10_economic_calendar_playwright.py",
            "tests/e2e/test_admin_design_system_components_playwright.py",
        ),
    ),
    "chart": RegressionSuite(
        name="chart",
        description="Biểu đồ /admin/chart, trade-chart, chỉ báo, Insights và Dock.",
        unit_tests=(
            "tests/unit/test_admin_market_chart.py",
            "tests/unit/test_bot_reporting.py",
        ),
        e2e_tests=(
            "tests/e2e/test_admin_market_chart_playwright.py",
            "tests/e2e/test_cry339_trade_chart_playwright.py",
        ),
    ),
    "reports": RegressionSuite(
        name="reports",
        description="Báo cáo bot/workspace, bộ lọc nhiều tham số, macro H06 và signal outcomes.",
        unit_tests=(
            "tests/unit/test_bot_reporting.py",
            "tests/unit/test_bot_reports_api.py",
            "tests/unit/test_cry371_report_filters_comparison.py",
            "tests/unit/test_ai4_macro_calendar.py",
            "tests/unit/test_cry430_signal_outcomes_page.py",
        ),
        e2e_tests=(
            "tests/e2e/test_cry371_reports_filters_playwright.py",
            "tests/e2e/test_cry430_signal_outcomes_playwright.py",
            "tests/e2e/test_cry374_market_context_playwright.py",
        ),
    ),
    "learning": RegressionSuite(
        name="learning",
        description="Learning Registry, Training, Splits, Scoring, Observations & Paper Perf.",
        unit_tests=(
            "tests/unit/test_learning_training_admin.py",
            "tests/unit/test_learning_observations_admin.py",
            "tests/unit/test_learning_scorer_admin_page.py",
            "tests/unit/test_learning_paper_performance_admin_router.py",
            "tests/unit/test_cry115_admin_ui_debt.py",
        ),
        e2e_tests=(
            "tests/e2e/test_wp06_learning_registry_scoring_playwright.py",
            "tests/e2e/test_wp06_learning_pipeline_pages_playwright.py",
            "tests/e2e/test_admin_learning_paper_performance_playwright.py",
        ),
    ),
    "security": RegressionSuite(
        name="security",
        description="RBAC, CSRF, Route Policy, Bot Scope, Security Headers và Least-Privilege ACL.",
        unit_tests=(
            "tests/unit/test_sec18_route_policy.py",
            "tests/unit/test_sec25_bot_grants.py",
            "tests/unit/test_sec28_origin_and_csrf.py",
            "tests/unit/test_sec29_30_http_limits.py",
            "tests/unit/test_security_headers.py",
            "tests/unit/test_cry421_report_reader_role.py",
            "tests/unit/test_cry496_bot_operations_least_privilege.py",
        ),
        e2e_tests=(),
    ),
    "db_compose": RegressionSuite(
        name="db_compose",
        description="Migration upgrade/downgrade, RLS InitPlan & least-privilege PostgreSQL.",
        unit_tests=(),
        e2e_tests=(
            "tests/e2e/test_admin_report_reader_rls_and_chart_e2e.py",
            "tests/e2e/test_db_role_least_privilege.py",
            "tests/e2e/test_cry421_report_reader_role.py",
            "tests/e2e/test_cry238_outbox_archive.py",
        ),
        requires_compose=True,
    ),
}


def _dedupe_existing(paths: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for rel in paths:
        if rel in seen:
            continue
        full = ROOT / rel
        if not full.exists():
            raise FileNotFoundError(f"Thiếu tệp kiểm thử trong cấu hình regression: {rel}")
        seen.add(rel)
        ordered.append(rel)
    return ordered


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Chạy regression test theo từng nhóm chức năng hoặc toàn hệ thống."
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="Liệt kê các nhóm regression test và số tệp kiểm thử tương ứng.",
    )
    parser.add_argument(
        "--suite",
        nargs="+",
        choices=tuple(SUITES),
        help="Chọn một hoặc nhiều nhóm cần chạy (vd: --suite chart admin_ui).",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Chạy tất cả các nhóm mặc định (không gồm db_compose trừ khi có --include-compose).",
    )
    parser.add_argument(
        "--include-compose",
        action="store_true",
        help="Gộp thêm nhóm db_compose (cần Docker Compose hoạt động).",
    )
    parser.add_argument(
        "--unit-only",
        action="store_true",
        help="Chỉ chạy unit test trong các nhóm đã chọn để kiểm tra nhanh.",
    )
    parser.add_argument(
        "--with-ruff",
        action="store_true",
        help="Chạy ruff check trước khi chạy pytest.",
    )
    parser.add_argument(
        "--fail-fast",
        action="store_true",
        help="Dừng ngay ở lỗi đầu tiên (-x).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.list:
        for suite in SUITES.values():
            compose_note = " [Docker Compose]" if suite.requires_compose else ""
            print(
                f"- {suite.name}{compose_note}: {suite.description} "
                f"(unit={len(suite.unit_tests)}, e2e={len(suite.e2e_tests)})"
            )
        return 0

    selected_names: list[str] = []
    if args.all:
        selected_names = [name for name, suite in SUITES.items() if not suite.requires_compose]
    elif args.suite:
        selected_names = list(args.suite)
    if args.include_compose and "db_compose" not in selected_names:
        selected_names.append("db_compose")

    if not selected_names:
        parser.print_help()
        return 2

    raw_paths: list[str] = []
    for name in selected_names:
        suite = SUITES[name]
        raw_paths.extend(suite.unit_tests)
        if not args.unit_only:
            raw_paths.extend(suite.e2e_tests)

    test_paths = _dedupe_existing(raw_paths)
    if not test_paths:
        print("Không có tệp kiểm thử nào phù hợp với tùy chọn đã chọn.")
        return 0

    if args.with_ruff:
        ruff_cmd = [sys.executable, "-m", "ruff", "check", "src", "scripts/run_regression.py"]
        print(f"+ {' '.join(ruff_cmd)}")
        if subprocess.run(ruff_cmd, cwd=ROOT, check=False).returncode != 0:
            return 1

    pytest_cmd = [sys.executable, "-m", "pytest", *test_paths, "-q"]
    if args.fail_fast:
        pytest_cmd.append("-x")
    print(f"+ Chạy {len(test_paths)} tệp kiểm thử cho nhóm: {', '.join(selected_names)}")
    result = subprocess.run(pytest_cmd, cwd=ROOT, check=False)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
