"""Hồi quy cho các tiện ích dùng chung và nợ giao diện CRY-115."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src" / "trading_bot" / "static"
ADMIN = ROOT / "src" / "trading_bot" / "admin"


def test_shared_ui_kit_owns_key_value_and_horizontal_kpi_primitives() -> None:
    css = (STATIC / "admin.css").read_text(encoding="utf-8")

    assert re.search(r"(?m)^\.kv-grid\s*\{", css)
    assert re.search(r"(?m)^\.kpi-card--h\s*\{", css)


def test_clipboard_api_is_owned_by_one_shared_helper() -> None:
    base = (ROOT / "src/trading_bot/templates/admin/base.html").read_text(encoding="utf-8")
    assert "/static/copy-to-clipboard.js" in base

    uses = [
        "reports.js",
        "account.js",
        "dashboard-live.js",
        "bot-detail.js",
        "research-sources.js",
        "pages/strategy-ui.js",
        "pages/ops.js",
        "pages/learning-ui.js",
    ]
    assert "navigator.clipboard.writeText" in (STATIC / "copy-to-clipboard.js").read_text(
        encoding="utf-8"
    )
    for name in uses:
        assert "navigator.clipboard.writeText" not in (STATIC / name).read_text(encoding="utf-8")


def test_shared_clipboard_helper_never_exposes_one_time_secret_in_toast() -> None:
    helper = (STATIC / "copy-to-clipboard.js").read_text(encoding="utf-8")
    assert "data-copy-secret" in helper
    assert "options.secretMessage" in helper
    assert 'String(value ?? "")' in helper
    assert "message: value" not in helper


def test_multiselect_search_stays_before_wrapping_selected_chips() -> None:
    css = (STATIC / "admin.css").read_text(encoding="utf-8")
    assert re.search(
        r"\.ts-wrapper\.multi \.ts-control\s*>\s*input[^}]*order:\s*-1",
        css,
        flags=re.DOTALL,
    )


def test_learning_html_routers_use_shared_html_error_boundary() -> None:
    router_files = (
        "learning_training_page_router.py",
        "learning_model_registry_page_router.py",
        "learning_split_page_router.py",
        "learning_scoring_page_router.py",
        "learning_observations_page_router.py",
        "learning_scorer_model_card_router.py",
    )
    for filename in router_files:
        source = (ADMIN / filename).read_text(encoding="utf-8")
        assert "AdminHTMLRoute" in source, filename
        assert "route_class=AdminHTMLRoute" in source, filename


def test_metric_tooltip_is_opaque_and_chart_summary_explains_volume() -> None:
    css = (STATIC / "admin.css").read_text(encoding="utf-8")
    bubble = css.split(".metric-help__bubble {", maxsplit=1)[1].split("}", maxsplit=1)[0]
    assert "background: var(--bg-base)" in bubble
    assert "backdrop-filter: none" in bubble
    chart = (ROOT / "src/trading_bot/templates/admin/market_chart.html").read_text(encoding="utf-8")
    assert 'help_icon("candle_volume")' in chart


def test_glossary_has_one_canonical_row_for_duplicate_futures_terms() -> None:
    glossary = (ROOT / "docs/research/glossary-vi.md").read_text(encoding="utf-8")
    for term in ("Basis", "Open interest (OI)", "Long/short ratio"):
        rows = [line for line in glossary.splitlines() if line.startswith(f"| {term} |")]
        assert len(rows) == 1, term


def test_registry_page_defers_long_history_to_server_pagination() -> None:
    template = (ROOT / "src/trading_bot/templates/admin/learning_model_registry.html").read_text(
        encoding="utf-8"
    )
    router = (ADMIN / "learning_model_registry_page_router.py").read_text(encoding="utf-8")
    assert 'data-admin-pagination-items=".learning-registry-card"' not in template
    assert "page_size = 20" in router
    assert "list_events_for_entries" in router
