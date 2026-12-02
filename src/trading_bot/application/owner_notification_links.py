"""Dựng deep link Owner từ cấu hình tin cậy, không dùng URL do payload cung cấp."""

from __future__ import annotations

from collections.abc import Sequence
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from trading_bot.common.http_limits import parse_allowed_hosts


def _configured_host_matches(hostname: str, port: int | None, allowed_hosts: Sequence[str]) -> bool:
    """So khớp hostname/port với allowlist; wildcard chỉ nhận subdomain."""
    for configured in allowed_hosts:
        expected = configured.strip().lower()
        if expected == "*":
            continue
        try:
            host_config = urlsplit(f"//{expected}")
            expected_host = host_config.hostname or ""
            expected_port = host_config.port
        except ValueError:
            continue
        if (
            not expected_host
            or host_config.username is not None
            or host_config.password is not None
        ):
            continue
        if expected_host.startswith("*."):
            suffix = expected_host[1:]
            host_matches = hostname.endswith(suffix) and hostname != suffix[1:]
        else:
            host_matches = hostname == expected_host
        # HTTPS mặc định có thể được viết tường minh là :443.
        port_matches = expected_port == port or (expected_port is None and port in {None, 443})
        if host_matches and port_matches:
            return True
    return False


def build_owner_notification_url(
    event_id: UUID,
    *,
    admin_base_url: str,
    allowed_hosts: Sequence[str],
) -> str | None:
    """Trả HTTPS deep link chỉ khi origin khớp Host allowlist đã cấu hình."""
    if not admin_base_url or not allowed_hosts:
        return None
    try:
        configured_hosts = parse_allowed_hosts(",".join(allowed_hosts))
        base_url = admin_base_url.strip()
        if any(ord(char) < 32 or char == "\\" for char in base_url):
            return None
        parsed = urlsplit(base_url)
        port = parsed.port
    except ValueError, TypeError:
        return None
    hostname = parsed.hostname.lower() if parsed.hostname else ""
    if (
        parsed.scheme.lower() != "https"
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or (port is not None and not 1 <= port <= 65535)
        or not _configured_host_matches(hostname, port, configured_hosts)
    ):
        return None
    return urlunsplit(("https", parsed.netloc.lower(), f"/admin/notifications/{event_id}", "", ""))
