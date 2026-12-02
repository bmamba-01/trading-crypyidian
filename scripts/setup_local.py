from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

_RUNNING_SERVICES = (
    "postgres",
    "object-store",
    "admin-web",
    "trading-runtime",
    "execution-gateway",
    "ingestion-worker",
    "trainer-worker",
)
_ONE_SHOT_SERVICES = ("mfa-volume-provisioner", "db-provisioner", "migrator")
_COMPOSE = ("docker", "compose", "--profile", "paper")


class SetupError(RuntimeError):
    """Lỗi setup local đã được rút gọn, không kèm stdout/stderr của tiến trình con."""


@dataclass(frozen=True, slots=True)
class ComposeServiceState:
    """Trạng thái an toàn cần dùng để quyết định service local đã sẵn sàng hay chưa."""

    state: str
    health: str
    exit_code: int | None


@dataclass(frozen=True, slots=True)
class ServiceAssessment:
    """Tổng hợp service hỏng và service vẫn đang chờ."""

    ready: bool
    failed: tuple[str, ...]
    pending: tuple[str, ...]


def ensure_local_env(repo_root: Path) -> bool:
    """Tạo `.env` độc quyền từ mẫu nếu chưa có; tuyệt đối không sửa tệp đã tồn tại."""
    template_path = repo_root / ".env.example"
    env_path = repo_root / ".env"
    try:
        content = template_path.read_bytes()
    except OSError as exc:
        raise SetupError("Không đọc được tệp cấu hình mẫu `.env.example`.") from exc

    try:
        descriptor = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    except OSError as exc:
        raise SetupError("Không thể tạo tệp cấu hình local `.env`.") from exc

    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as exc:
        raise SetupError("Không thể ghi đầy đủ tệp cấu hình local `.env`.") from exc
    return True


def read_compose_services(output: str) -> dict[str, tuple[ComposeServiceState, ...]]:
    """Đọc JSON Lines từ Compose và gom mọi container theo tên service."""
    grouped: dict[str, list[ComposeServiceState]] = {}
    for line_number, line in enumerate(output.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SetupError(f"Compose trả JSON không hợp lệ ở dòng {line_number}.") from exc
        if not isinstance(row, dict):
            raise SetupError(f"Compose trả đối tượng service không hợp lệ ở dòng {line_number}.")

        service = row.get("Service")
        state = row.get("State")
        health = row.get("Health") or ""
        exit_code = row.get("ExitCode")
        if not isinstance(service, str) or not service or not isinstance(state, str) or not state:
            raise SetupError(f"Compose thiếu tên hoặc trạng thái service ở dòng {line_number}.")
        if not isinstance(health, str):
            raise SetupError(f"Compose trả trạng thái health không hợp lệ ở dòng {line_number}.")
        if exit_code is not None and (
            not isinstance(exit_code, int) or isinstance(exit_code, bool)
        ):
            raise SetupError(f"Compose trả mã thoát không hợp lệ ở dòng {line_number}.")

        grouped.setdefault(service, []).append(
            ComposeServiceState(state=state.lower(), health=health.lower(), exit_code=exit_code)
        )
    return {name: tuple(instances) for name, instances in grouped.items()}


def check_local_services(
    services: dict[str, tuple[ComposeServiceState, ...]],
) -> ServiceAssessment:
    """Chỉ chấp nhận service PAPER khỏe mạnh và mọi service khởi tạo thoát mã 0."""
    failed: list[str] = []
    pending: list[str] = []

    for service in _RUNNING_SERVICES:
        instances = services.get(service, ())
        if not instances:
            pending.append(f"{service}: chưa xuất hiện trong Compose")
            continue
        for index, instance in enumerate(instances, start=1):
            suffix = f"#{index}" if len(instances) > 1 else ""
            if instance.state in {"exited", "dead", "restarting"}:
                failed.append(f"{service}{suffix}: dừng ở trạng thái {instance.state}")
            elif instance.health == "unhealthy":
                failed.append(f"{service}{suffix}: healthcheck báo unhealthy")
            elif instance.state != "running" or instance.health != "healthy":
                pending.append(f"{service}{suffix}: đang chờ chạy khỏe mạnh")

    for service in _ONE_SHOT_SERVICES:
        instances = services.get(service, ())
        if not instances:
            pending.append(f"{service}: chưa xuất hiện trong Compose")
            continue
        for index, instance in enumerate(instances, start=1):
            suffix = f"#{index}" if len(instances) > 1 else ""
            if instance.state == "exited" and instance.exit_code == 0:
                continue
            if instance.state == "exited" and instance.exit_code is not None:
                failed.append(f"{service}{suffix}: thoát mã {instance.exit_code}")
            else:
                pending.append(f"{service}{suffix}: đang chờ hoàn tất")

    return ServiceAssessment(
        ready=not failed and not pending,
        failed=tuple(failed),
        pending=tuple(pending),
    )


def _run_step(
    command: Sequence[str],
    repo_root: Path,
    runner: Callable[..., subprocess.CompletedProcess[str]],
    step: str,
) -> subprocess.CompletedProcess[str]:
    try:
        result = runner(
            list(command),
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise SetupError(f"{step} không chạy được ({type(exc).__name__}).") from exc
    if result.returncode != 0:
        raise SetupError(f"{step} thất bại (mã thoát {result.returncode}).")
    return result


def _admin_port(output: str) -> int:
    line = next((value.strip() for value in output.splitlines() if value.strip()), "")
    port_text = line.rsplit(":", maxsplit=1)[-1]
    if not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
        raise SetupError("Không xác định được cổng local của admin-web từ Docker Compose.")
    return int(port_text)


def run_setup(
    repo_root: Path,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleep: Callable[[float], None] = time.sleep,
    timeout_seconds: int = 300,
    poll_seconds: float = 2.0,
) -> None:
    """Chuẩn bị cấu hình, kiểm tra rồi khởi chạy stack PAPER mà không xóa dữ liệu."""
    if timeout_seconds <= 0 or poll_seconds <= 0:
        raise ValueError("Thời hạn và chu kỳ kiểm tra phải lớn hơn 0.")

    root = repo_root.resolve()
    if not (root / "compose.yaml").is_file() or not (root / ".env.example").is_file():
        raise SetupError("Thư mục setup không phải gốc repo: cần `compose.yaml` và `.env.example`.")

    if ensure_local_env(root):
        print("Đã tạo `.env` từ `.env.example`.")
    else:
        print("Giữ nguyên `.env` hiện có.")

    print("Đang chuẩn bị secret hạ tầng local…")
    _run_step(
        (sys.executable, str(root / "scripts" / "prepare_local_secrets.py")),
        root,
        runner,
        "Chuẩn bị secret local",
    )

    print("Đang kiểm tra cấu hình Docker Compose PAPER…")
    _run_step((*_COMPOSE, "config", "--quiet"), root, runner, "Xác thực Compose")

    print("Đang dựng và khởi chạy stack PAPER local…")
    _run_step((*_COMPOSE, "up", "--detach", "--build"), root, runner, "Khởi chạy Compose")

    deadline = time.monotonic() + timeout_seconds
    status_command = (*_COMPOSE, "ps", "--all", "--format", "json")
    while True:
        status_result = _run_step(status_command, root, runner, "Đọc trạng thái Compose")
        assessment = check_local_services(read_compose_services(status_result.stdout))
        if assessment.ready:
            break
        if assessment.failed:
            details = "; ".join(assessment.failed)
            raise SetupError(f"Stack PAPER có service lỗi: {details}.")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            details = "; ".join(assessment.pending)
            raise SetupError(f"Hết thời gian chờ service PAPER: {details}.")
        sleep(min(poll_seconds, remaining))

    port_result = _run_step(
        (*_COMPOSE, "port", "admin-web", "8000"),
        root,
        runner,
        "Đọc cổng admin-web",
    )
    port = _admin_port(port_result.stdout)
    print(f"Setup PAPER local hoàn tất. Admin web: http://127.0.0.1:{port}")
    print("Owner/MFA được khởi tạo riêng theo README.")
    print("Setup này không tạo dữ liệu tài khoản hoặc bot.")


def main() -> int:
    """Chạy setup từ thư mục repo chứa script này."""
    repo_root = Path(__file__).resolve().parents[1]
    try:
        run_setup(repo_root)
    except SetupError as exc:
        print(f"Setup PAPER local thất bại: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
