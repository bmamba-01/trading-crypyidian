"""Kiểm thử CRY-271 (OPS07D): rà template HTML, chống SSRF, quét secret & threat model."""

from __future__ import annotations

from pathlib import Path

import pytest

from trading_bot.observability.security_review import (
    scan_templates_for_unsafe_html,
    validate_public_fetch_url,
    verify_ops07d_threat_model_document,
)
from trading_bot.observability.supply_chain import scan_repository_for_leaked_secrets


def test_all_repo_templates_pass_unsafe_html_and_script_scan() -> None:
    """Toàn bộ template thật của dự án không có `| safe` trái phép, inline script hay CDN ngoài."""
    findings = scan_templates_for_unsafe_html(Path("src/trading_bot/templates"))
    assert findings == []


def test_template_scanner_catches_html_injection_and_external_cdn(tmp_path: Path) -> None:
    """Bộ quét phát hiện ngay `| safe` dữ liệu lạ, inline `<script>` và CDN ngoài."""
    bad = tmp_path / "admin"
    bad.mkdir(parents=True)
    (bad / "vuln.html").write_text(
        "{{ ai_html | safe }}<script>alert(1)</script><script src='https://evil.test/a.js'></script>",
        encoding="utf-8",
    )
    findings = scan_templates_for_unsafe_html(tmp_path)
    assert any(f.startswith("UNSAFE_JINJA_FILTER:") for f in findings)
    assert any(f.startswith("UNSAFE_SCRIPT_TAG:") for f in findings)
    assert any(f.startswith("EXTERNAL_ASSET_URL:") for f in findings)


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://api.binance.com/fapi/v1/time",
        "https://localhost/admin",
        "https://127.0.0.1:8080/health",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.5/internal",
        "https://[::ffff:127.0.0.1]/admin",
        "https://metadata.internal/secret",
        "https://user:pass@example.com/feed",
    ],
)
def test_validate_public_fetch_url_blocks_ssrf_vectors(bad_url: str) -> None:
    """Chặn HTTP, localhost, IP nội bộ/metadata và userinfo để phòng SSRF."""
    with pytest.raises(ValueError, match="HTTPS|userinfo|hostname|nội bộ"):
        validate_public_fetch_url(bad_url)


def test_validate_public_fetch_url_allows_clean_https() -> None:
    """Cho phép URL HTTPS công khai hợp lệ."""
    assert (
        validate_public_fetch_url("https://fapi.binance.com/fapi/v1/exchangeInfo")
        == "https://fapi.binance.com/fapi/v1/exchangeInfo"
    )


def test_ops07d_threat_model_and_repo_secret_scan() -> None:
    """Tài liệu Threat Model đủ mục ký duyệt và repo không lộ secret thật."""
    doc_issues = verify_ops07d_threat_model_document(
        Path("docs/operations/ops07d-security-review-and-threat-model.md")
    )
    assert doc_issues == []
    scan = scan_repository_for_leaked_secrets(Path("src/trading_bot"))
    assert scan.passed is True
    assert scan.findings == ()
