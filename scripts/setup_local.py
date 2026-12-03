from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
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
_START_FAILURE_STATUS_TIMEOUT_SECONDS = 10.0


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

    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", prefix=".env.", suffix=".tmp", dir=repo_root, delete=False
        ) as stream:
            temporary_path = Path(stream.name)
            os.fchmod(stream.fileno(), 0o600)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary_path, env_path)
        except FileExistsError:
            return False
        return True
    except OSError as exc:
        raise SetupError("Không thể tạo đầy đủ tệp cấu hình local `.env`.") from exc
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise SetupError("Không dọn được tệp cấu hình local tạm thời.") from exc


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
        health = row.get("Health", "")
        exit_code = row.get("ExitCode")
        if not isinstance(service, str) or not service:
            raise SetupError(f"Compose thiếu tên service ở dòng {line_number}.")
        if not isinstance(state, str) or not state:
            raise SetupError(f"Compose thiếu trạng thái service {service} ở dòng {line_number}.")
        if not isinstance(health, str):
            raise SetupError(
                f"Compose trả trạng thái health không hợp lệ cho {service} ở dòng {line_number}."
            )
        if exit_code is not None and (
            not isinstance(exit_code, int) or isinstance(exit_code, bool)
        ):
            raise SetupError(
                f"Compose trả mã thoát không hợp lệ cho {service} ở dòng {line_number}."
            )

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
    *,
    timeout_seconds: float | None = None,
    timeout_message: str | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        options: dict[str, object] = {
            "cwd": repo_root,
            "capture_output": True,
            "text": True,
            "check": False,
        }
        if timeout_seconds is not None:
            options["timeout"] = timeout_seconds
        result = runner(
            list(command),
            **options,
        )
    except subprocess.TimeoutExpired as exc:
        raise SetupError(timeout_message or f"{step} hết thời gian chờ.") from exc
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

    status_command = (*_COMPOSE, "ps", "--all", "--format", "json")
    print("Đang dựng và khởi chạy stack PAPER local…")
    try:
        _run_step((*_COMPOSE, "up", "--detach", "--build"), root, runner, "Khởi chạy Compose")
    except SetupError as start_error:
        try:
            diagnostic = _run_step(
                status_command,
                root,
                runner,
                "Đọc trạng thái Compose sau lỗi khởi chạy",
                timeout_seconds=min(_START_FAILURE_STATUS_TIMEOUT_SECONDS, float(timeout_seconds)),
            )
            diagnostic_assessment = check_local_services(read_compose_services(diagnostic.stdout))
        except SetupError:
            raise start_error from None
        if diagnostic_assessment.failed:
            details = "; ".join(diagnostic_assessment.failed)
            raise SetupError(
                f"{start_error} Stack PAPER có service lỗi: {details}."
            ) from start_error
        raise start_error

    deadline = time.monotonic() + timeout_seconds
    assessment: ServiceAssessment | None = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            pending = assessment.pending if assessment is not None else ()
            if not pending:
                pending = tuple(
                    f"{service}: chưa xác nhận trạng thái"
                    for service in (*_RUNNING_SERVICES, *_ONE_SHOT_SERVICES)
                )
            raise SetupError(f"Hết thời gian chờ service PAPER: {'; '.join(pending)}.")
        pending = (
            assessment.pending
            if assessment is not None
            else tuple(
                f"{service}: chưa xuất hiện trong Compose"
                for service in (*_RUNNING_SERVICES, *_ONE_SHOT_SERVICES)
            )
        )
        status_result = _run_step(
            status_command,
            root,
            runner,
            "Đọc trạng thái Compose",
            timeout_seconds=remaining,
            timeout_message=f"Hết thời gian chờ service PAPER: {'; '.join(pending)}.",
        )
        assessment = check_local_services(read_compose_services(status_result.stdout))
        if time.monotonic() >= deadline:
            details = "; ".join(assessment.pending)
            if assessment.ready:
                details = "Compose chỉ trả trạng thái sẵn sàng sau thời hạn chờ"
            raise SetupError(f"Hết thời gian chờ service PAPER: {details}.")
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
    print("Xem log: docker compose --profile paper logs -f admin-web")
    print("Dừng stack, giữ volume: docker compose --profile paper down")
    print("Owner/MFA được khởi tạo riêng theo README.")
    print("Setup này không tạo dữ liệu tài khoản hoặc bot.")


def main() -> int:
    """Chạy setup từ thư mục repo hiện tại."""
    repo_root = Path.cwd().resolve()
    try:
        run_setup(repo_root)
    except SetupError as exc:
        print(f"Setup PAPER local thất bại: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
