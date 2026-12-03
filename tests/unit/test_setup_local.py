from __future__ import annotations

import importlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _subject() -> Any:
    script_path = REPO_ROOT / "scripts" / "setup_local.py"
    if not script_path.is_file():
        pytest.fail("scripts/setup_local.py chưa được triển khai")
    return importlib.import_module("scripts.setup_local")


def _make_repo(root: Path, template: str = "TRADING_BOT_TRADING_MODE=PAPER\n") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / ".env.example").write_text(template, encoding="utf-8")
    (root / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    return root


def _status(service: str, state: str, health: str = "", exit_code: int = 0) -> str:
    return json.dumps(
        {
            "Service": service,
            "State": state,
            "Health": health,
            "ExitCode": exit_code,
        }
    )


def _healthy_services() -> str:
    running = (
        "postgres",
        "object-store",
        "admin-web",
        "trading-runtime",
        "execution-gateway",
        "ingestion-worker",
        "trainer-worker",
    )
    one_shots = ("mfa-volume-provisioner", "db-provisioner", "migrator")
    rows = [_status(service, "running", "healthy") for service in running]
    rows.extend(_status(service, "exited") for service in one_shots)
    return "\n".join(rows)


def test_ensure_local_env_copies_template_once_with_private_mode(tmp_path: Path) -> None:
    subject = _subject()
    _make_repo(tmp_path, "TRADING_BOT_APP_ENV=local\nTRADING_BOT_TRADING_MODE=PAPER\n")

    assert subject.ensure_local_env(tmp_path) is True
    env_file = tmp_path / ".env"
    assert env_file.read_bytes() == (tmp_path / ".env.example").read_bytes()
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert subject.ensure_local_env(tmp_path) is False
    assert env_file.read_bytes() == b"TRADING_BOT_APP_ENV=local\nTRADING_BOT_TRADING_MODE=PAPER\n"


def test_ensure_local_env_preserves_existing_bytes_and_mode(tmp_path: Path) -> None:
    subject = _subject()
    _make_repo(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_bytes(b"CUSTOM=value\r\n")
    env_file.chmod(0o640)
    before = (
        env_file.read_bytes(),
        stat.S_IMODE(env_file.stat().st_mode),
        env_file.stat().st_mtime_ns,
    )

    assert subject.ensure_local_env(tmp_path) is False
    assert (
        env_file.read_bytes(),
        stat.S_IMODE(env_file.stat().st_mode),
        env_file.stat().st_mtime_ns,
    ) == before


def test_ensure_local_env_does_not_overwrite_file_created_during_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject = _subject()
    _make_repo(tmp_path, "TEMPLATE=value\n")
    env_file = tmp_path / ".env"
    real_link = os.link
    wrote_racer = False

    def racing_link(
        source: str | bytes | os.PathLike[str], destination: str | bytes | os.PathLike[str]
    ) -> None:
        nonlocal wrote_racer
        if Path(destination) == env_file and not wrote_racer:
            wrote_racer = True
            env_file.write_bytes(b"OTHER_WRITER=value\n")
        real_link(source, destination)

    monkeypatch.setattr(subject.os, "link", racing_link)

    assert subject.ensure_local_env(tmp_path) is False
    assert env_file.read_bytes() == b"OTHER_WRITER=value\n"


def test_ensure_local_env_cleans_temporary_file_after_write_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject = _subject()
    _make_repo(tmp_path, "TRADING_BOT_APP_ENV=local\n")

    def fail_fchmod(descriptor: int, mode: int) -> None:
        raise OSError("permission denied")

    monkeypatch.setattr(subject.os, "fchmod", fail_fchmod)
    with pytest.raises(subject.SetupError):
        subject.ensure_local_env(tmp_path)

    assert not (tmp_path / ".env").exists()
    assert list(tmp_path.glob(".env.*.tmp")) == []


def test_read_compose_services_parses_json_lines_and_rejects_invalid_lines() -> None:
    subject = _subject()
    output = "\n".join(
        (
            _status("postgres", "running", "healthy"),
            _status("trading-runtime", "running", "healthy"),
            _status("trading-runtime", "running", "healthy"),
        )
    )

    parsed = subject.read_compose_services(output)
    assert len(parsed["trading-runtime"]) == 2
    assert parsed["postgres"][0].health == "healthy"
    with pytest.raises(subject.SetupError, match="JSON"):
        subject.read_compose_services("not-json")


def test_read_compose_services_rejects_wrong_health_and_exit_code_types() -> None:
    subject = _subject()

    for invalid_health in ({}, [], False, None):
        with pytest.raises(subject.SetupError, match="postgres"):
            subject.read_compose_services(
                json.dumps(
                    {
                        "Service": "postgres",
                        "State": "running",
                        "Health": invalid_health,
                        "ExitCode": 0,
                    }
                )
            )

    with pytest.raises(subject.SetupError, match="migrator"):
        subject.read_compose_services(
            json.dumps(
                {
                    "Service": "migrator",
                    "State": "exited",
                    "Health": "",
                    "ExitCode": "0",
                }
            )
        )


def test_check_local_services_requires_all_paper_services_and_successful_one_shots() -> None:
    subject = _subject()
    valid = subject.read_compose_services(_healthy_services())

    assessment = subject.check_local_services(valid)
    assert assessment.ready is True
    assert assessment.failed == ()
    assert assessment.pending == ()

    failed_rows = _healthy_services().replace(
        _status("migrator", "exited"), _status("migrator", "exited", exit_code=1)
    )
    failed = subject.check_local_services(subject.read_compose_services(failed_rows))
    assert failed.ready is False
    assert any("migrator" in reason for reason in failed.failed)

    missing = subject.check_local_services(
        subject.read_compose_services(_status("postgres", "running", "healthy"))
    )
    assert missing.ready is False
    assert any("admin-web" in reason for reason in missing.pending)


def test_run_setup_orders_prepare_config_up_and_status_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    subject = _subject()
    _make_repo(tmp_path)
    commands: list[list[str]] = []

    def runner(args: list[str], **kwargs: Any) -> CompletedProcess[str]:
        command = list(args)
        commands.append(command)
        if "ps" in command:
            return CompletedProcess(command, 0, _healthy_services(), "")
        if "port" in command:
            return CompletedProcess(command, 0, "127.0.0.1:8123\n", "")
        return CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subject.time, "monotonic", lambda: 0.0)
    subject.run_setup(tmp_path, runner=runner, sleep=lambda _: None)

    assert commands[0][0] == sys.executable
    assert commands[0][1].endswith("scripts/prepare_local_secrets.py")
    assert commands[1] == ["docker", "compose", "--profile", "paper", "config", "--quiet"]
    assert commands[2] == [
        "docker",
        "compose",
        "--profile",
        "paper",
        "up",
        "--detach",
        "--build",
    ]
    assert commands[3] == [
        "docker",
        "compose",
        "--profile",
        "paper",
        "ps",
        "--all",
        "--format",
        "json",
    ]
    assert commands[4] == ["docker", "compose", "--profile", "paper", "port", "admin-web", "8000"]
    output = capsys.readouterr().out
    assert "docker compose --profile paper logs -f admin-web" in output
    assert "docker compose --profile paper down" in output


def test_run_setup_refuses_root_without_compose_before_writing_env(
    tmp_path: Path,
) -> None:
    subject = _subject()
    _make_repo(tmp_path)
    (tmp_path / "compose.yaml").unlink()
    commands: list[list[str]] = []

    def runner(args: list[str], **kwargs: Any) -> CompletedProcess[str]:
        command = list(args)
        commands.append(command)
        if "ps" in command:
            return CompletedProcess(command, 0, _healthy_services(), "")
        if "port" in command:
            return CompletedProcess(command, 0, "127.0.0.1:8123\n", "")
        return CompletedProcess(command, 0, "", "")

    with pytest.raises(subject.SetupError, match="compose.yaml"):
        subject.run_setup(tmp_path, runner=runner, sleep=lambda _: None)

    assert not (tmp_path / ".env").exists()
    assert commands == []


def test_main_uses_current_directory_and_refuses_outside_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject = _subject()
    monkeypatch.chdir(tmp_path)
    received_roots: list[Path] = []

    def reject_root(repo_root: Path, **kwargs: Any) -> None:
        received_roots.append(repo_root)
        raise subject.SetupError("bad repository root")

    monkeypatch.setattr(subject, "run_setup", reject_root)

    assert subject.main() == 1
    assert received_roots == [tmp_path.resolve()]
    assert not (tmp_path / ".env").exists()


def test_run_setup_stops_before_up_when_config_validation_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject = _subject()
    _make_repo(tmp_path)
    commands: list[list[str]] = []

    def runner(args: list[str], **kwargs: Any) -> CompletedProcess[str]:
        command = list(args)
        commands.append(command)
        if "config" in command:
            return CompletedProcess(command, 1, "compose-canary-secret", "invalid config")
        return CompletedProcess(command, 0, "", "")

    with pytest.raises(subject.SetupError) as captured:
        subject.run_setup(tmp_path, runner=runner, sleep=lambda _: None)

    assert "compose" in str(captured.value).lower()
    assert "compose-canary-secret" not in str(captured.value)
    assert not any("up" in command for command in commands)


def test_run_setup_reports_failed_migrator_after_compose_up_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject = _subject()
    _make_repo(tmp_path)
    secret = "compose-canary-secret"

    def runner(args: list[str], **kwargs: Any) -> CompletedProcess[str]:
        if "up" in args:
            return CompletedProcess(args, 1, secret, "migration failed")
        if "ps" in args:
            rows = _healthy_services().splitlines()
            rows = [
                _status("migrator", "exited", exit_code=2)
                if '"Service": "migrator"' in row
                else row
                for row in rows
            ]
            return CompletedProcess(args, 0, "\n".join(rows), "")
        return CompletedProcess(args, 0, "", "")

    with pytest.raises(subject.SetupError) as captured:
        subject.run_setup(tmp_path, runner=runner, sleep=lambda _: None)

    assert "migrator" in str(captured.value)
    assert "2" in str(captured.value)
    assert secret not in str(captured.value)


def test_run_setup_times_out_with_missing_or_unhealthy_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject = _subject()
    _make_repo(tmp_path)
    elapsed = 0.0
    commands: list[list[str]] = []

    def runner(args: list[str], **kwargs: Any) -> CompletedProcess[str]:
        command = list(args)
        commands.append(command)
        if "ps" in command:
            return CompletedProcess(command, 0, _status("postgres", "running", "healthy"), "")
        if "port" in command:
            return CompletedProcess(command, 0, "127.0.0.1:8123\n", "")
        return CompletedProcess(command, 0, "", "")

    def fake_sleep(seconds: float) -> None:
        nonlocal elapsed
        elapsed += seconds

    monkeypatch.setattr(subject.time, "monotonic", lambda: elapsed)
    with pytest.raises(subject.SetupError, match="admin-web"):
        subject.run_setup(
            tmp_path,
            runner=runner,
            sleep=fake_sleep,
            timeout_seconds=3,
            poll_seconds=2,
        )


def test_run_setup_bounds_compose_ps_timeout_and_names_waiting_services(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject = _subject()
    _make_repo(tmp_path)
    observed_timeouts: list[float | None] = []

    def runner(args: list[str], **kwargs: Any) -> CompletedProcess[str]:
        if "ps" in args:
            observed_timeouts.append(kwargs.get("timeout"))
            raise subprocess.TimeoutExpired(args, kwargs.get("timeout"))
        return CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(subject.time, "monotonic", lambda: 0.0)
    with pytest.raises(subject.SetupError, match="postgres"):
        subject.run_setup(tmp_path, runner=runner, sleep=lambda _: None, timeout_seconds=3)

    assert observed_timeouts == [3]


def test_run_setup_rejects_ready_snapshot_returned_after_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject = _subject()
    _make_repo(tmp_path)
    elapsed = 0.0

    def runner(args: list[str], **kwargs: Any) -> CompletedProcess[str]:
        nonlocal elapsed
        if "ps" in args:
            elapsed = 4.0
            return CompletedProcess(args, 0, _healthy_services(), "")
        return CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(subject.time, "monotonic", lambda: elapsed)
    with pytest.raises(subject.SetupError, match="thời gian chờ"):
        subject.run_setup(tmp_path, runner=runner, sleep=lambda _: None, timeout_seconds=3)


def test_setup_error_never_includes_compose_output_or_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subject = _subject()
    _make_repo(tmp_path)
    secret = "compose-output-secret-canary"

    def runner(args: list[str], **kwargs: Any) -> CompletedProcess[str]:
        command = list(args)
        if "config" in command:
            return CompletedProcess(command, 1, secret, secret)
        return CompletedProcess(command, 0, "", "")

    with pytest.raises(subject.SetupError) as captured:
        subject.run_setup(tmp_path, runner=runner, sleep=lambda _: None)

    assert secret not in str(captured.value)
