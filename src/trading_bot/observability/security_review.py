"""Cổng kiểm toán bảo mật OPS07D (CRY-271): rà HTML, chống SSRF và kiểm duyệt Threat Model."""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from urllib.parse import urlparse

# Chỉ cho phép `| safe` đúng 2 vị trí sinh QR SVG nội bộ (qr_svg.py), không nhận dữ liệu nguồn/AI.
ALLOWED_SAFE_TEMPLATE_FILES: frozenset[str] = frozenset(
    {
        "admin/account.html",
        "admin/invite_accept.html",
    }
)
_SAFE_FILTER_RE = re.compile(r"\{\{[^}]*\|\s*safe\b[^}]*\}\}")
_SCRIPT_TAG_RE = re.compile(r"<script\b([^>]*)>", re.IGNORECASE)
_EXTERNAL_ASSET_RE = re.compile(
    r"""<(?:script|link|img|iframe)\b[^>]*(?:src|href)\s*=\s*["']https?://""",
    re.IGNORECASE,
)


def scan_templates_for_unsafe_html(templates_root: Path) -> list[str]:
    """Quét toàn bộ template Jinja tìm `| safe` trái phép, inline script hoặc CDN ngoài."""
    findings: list[str] = []
    for path in sorted(templates_root.rglob("*.html")):
        rel = path.relative_to(templates_root).as_posix()
        content = path.read_text(encoding="utf-8")

        for match in _SAFE_FILTER_RE.finditer(content):
            expr = match.group(0)
            if rel not in ALLOWED_SAFE_TEMPLATE_FILES or "qr_svg" not in expr:
                findings.append(f"UNSAFE_JINJA_FILTER:{rel}:{expr}")

        for match in _SCRIPT_TAG_RE.finditer(content):
            attrs = match.group(1)
            has_local_src = bool(re.search(r"""src\s*=\s*["']/static/""", attrs, re.IGNORECASE))
            has_json_type = bool(
                re.search(r"""type\s*=\s*["']application/json["']""", attrs, re.IGNORECASE)
            )
            if not (has_local_src or has_json_type):
                findings.append(f"UNSAFE_SCRIPT_TAG:{rel}:<script{attrs}>")

        if _EXTERNAL_ASSET_RE.search(content):
            findings.append(f"EXTERNAL_ASSET_URL:{rel}")

    return findings


def validate_public_fetch_url(url: str) -> str:
    """Chặn SSRF: chỉ cho phép HTTPS công khai, cấm IP nội bộ/loopback/link-local & userinfo."""
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        raise ValueError("Chỉ cho phép URL HTTPS cho nguồn dữ liệu bên ngoài.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL nguồn không được chứa thông tin đăng nhập (userinfo).")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("URL nguồn thiếu hostname hợp lệ.")
    if host in {"localhost", "127.0.0.1", "::1"} or host.endswith(
        (".local", ".internal", ".localhost")
    ):
        raise ValueError("Cấm truy cập hostname nội bộ / loopback.")
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return cleaned

    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        raise ValueError("Cấm truy cập địa chỉ IP nội bộ hoặc đặc biệt (chống SSRF).")
    return cleaned


def verify_ops07d_threat_model_document(doc_path: Path) -> list[str]:
    """Xác minh tài liệu Threat Model & Security Review OPS07D đủ các mục ký duyệt bắt buộc."""
    if not doc_path.exists():
        return ["THREAT_MODEL_MISSING"]
    text = doc_path.read_text(encoding="utf-8")
    required_markers = (
        "STRIDE",
        "Critical",
        "High",
        "Medium",
        "Low",
        "Risk Acceptance",
        "Owner",
        "Hạn xử lý",
        "Ký duyệt",
    )
    lowered = text.lower()
    return [
        f"MISSING_SECTION:{marker}" for marker in required_markers if marker.lower() not in lowered
    ]
