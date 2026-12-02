"""Tiện ích seed dữ liệu kiểm thử PostgreSQL bằng tài khoản quản trị cục bộ."""

from pathlib import Path


def database_admin_seed_options(repo_root: Path) -> list[str]:
    """Trả tùy chọn Compose để seed fixture; các bước kiểm thử vẫn chạy bằng role ứng dụng."""
    return [
        "--volume",
        f"{repo_root / '.secrets'}:/run/test-secrets:ro",
        "-e",
        "TRADING_BOT_DATABASE_USER=crypidian_admin",
        "-e",
        "TRADING_BOT_DATABASE_PASSWORD_FILE=/run/test-secrets/postgres_password",
    ]
