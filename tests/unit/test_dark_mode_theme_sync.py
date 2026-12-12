"""Kiểm tra đồng bộ thuộc tính data-bs-theme và override dark mode cho Bootstrap."""

from __future__ import annotations

from pathlib import Path

STATIC_DIR = Path(__file__).parents[2] / "src" / "trading_bot" / "static"


def test_theme_scripts_sync_bootstrap_data_bs_theme() -> None:
    init_js = (STATIC_DIR / "theme-init.js").read_text(encoding="utf-8")
    toggle_js = (STATIC_DIR / "theme-toggle.js").read_text(encoding="utf-8")
    assert 'setAttribute("data-bs-theme", theme)' in init_js
    assert 'setAttribute("data-bs-theme", next)' in toggle_js


def test_admin_css_defines_dark_mode_overrides_for_bootstrap_components() -> None:
    css = (STATIC_DIR / "admin.css").read_text(encoding="utf-8")
    for selector in (
        '[data-theme="dark"] .text-muted',
        '[data-theme="dark"] .alert-info',
        '[data-theme="dark"] .card',
        '[data-theme="dark"] .list-group-item',
        '[data-theme="dark"] .form-control',
    ):
        assert selector in css
