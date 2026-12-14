"""Ngữ cảnh cho request đọc nền để không kéo dài phiên đăng nhập khi chỉ có polling."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token

_SESSION_ACTIVITY_ENABLED: ContextVar[bool] = ContextVar("session_activity_enabled", default=True)


def session_activity_enabled() -> bool:
    """Cho biết request hiện tại có được cập nhật mốc hoạt động của phiên hay không."""
    return _SESSION_ACTIVITY_ENABLED.get()


@contextmanager
def passive_session_read() -> Iterator[None]:
    """Tạm ngừng ghi hoạt động trong request đọc nền, vẫn giữ nguyên kiểm tra hết hạn phiên."""
    token: Token[bool] = _SESSION_ACTIVITY_ENABLED.set(False)
    try:
        yield
    finally:
        _SESSION_ACTIVITY_ENABLED.reset(token)
