"""MB-03: shared evidence tạo quyết định PAPER riêng cho từng bot."""

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

from scripts.docker_image import build_image_reference, ensure_image_available

# Bootstrap ngắn đọc gói JSON từ stdin: Windows giới hạn dòng lệnh 32.767 ký tự.
PROBE_BOOTSTRAP = (
    "import json,os,sys;p=json.load(sys.stdin);"
    "os.environ.update(MB03_PHASE=p['phase'],MB03_STATE=p['state']);"
    "exec(compile(p['code'],'multibot_decision.py','exec'),{'__name__':'__main__'})"
)


def test_shared_evidence_fans_out_to_two_paper_bots_without_duplicates() -> None:
    root = Path(__file__).parents[2]
    subprocess.run(
        [sys.executable, "scripts/prepare_local_secrets.py"],
        check=True,
        cwd=root,
        capture_output=True,
    )
    project = f"crypidian-mb03-e2e-{uuid.uuid4().hex[:10]}"
    image = build_image_reference(root)
    environment = os.environ | {"CRYPIDIAN_APP_IMAGE": image}
    base = [
        "docker",
        "compose",
        "--profile",
        "paper",
        "--project-name",
        project,
        "-f",
        "compose.yaml",
    ]

    def compose(*args, success=True, stdin=None):
        result = subprocess.run(
            base + list(args),
            cwd=root,
            env=environment,
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=240,
        )
        error_lines = [
            line
            for line in result.stderr.splitlines()
            if "sqlalchemy.exc." in line or "psycopg.errors." in line
        ]
        missing_columns = [
            line.split("column ", 1)[1].split(" ", 1)[0].strip('"')
            for line in error_lines
            if "UndefinedColumn:" in line and "column " in line
        ]
        assert (result.returncode == 0) is success, (
            args,
            result.stdout[-5000:],
            missing_columns,
            error_lines[-4:],
            result.stderr[-5000:],
        )
        return result

    probe = (root / "tests/e2e/probes/multibot_decision.py").read_text(encoding="utf-8")

    def run_probe(phase, state=None, service="migrator"):
        payload = json.dumps({"phase": phase, "state": json.dumps(state or {}), "code": probe})
        result = compose(
            "run",
            "--rm",
            "--no-deps",
            "-T",
            service,
            "python",
            "-c",
            PROBE_BOOTSTRAP,
            stdin=payload,
        )
        lines = result.stdout.strip().splitlines()
        return json.loads(lines[-1]) if lines else {}

    ensure_image_available(root, image)
    try:
        compose("up", "--detach", "--wait", "--wait-timeout", "180", "postgres")
        compose("run", "--rm", "--no-deps", "db-provisioner")
        # Probe runtime dùng model hiện hành; dùng head trước khi kiểm downgrade guard.
        compose(
            "run",
            "--rm",
            "--no-deps",
            "migrator",
            "alembic",
            "upgrade",
            "head",
        )
        seeded = run_probe("seed", service="db-provisioner")
        # Login thật của trading runtime chạy dispatcher/store/consumer của ứng dụng.
        dispatched = run_probe("dispatch", seeded, service="trading-runtime")
        decisions = dispatched["decisions"]
        assert [item["bot_id"] for item in decisions] == [seeded["bot_a1"], seeded["bot_a2"]]
        assert [item["strategy_release_id"] for item in decisions] == ["h01-v1", "h03-v1"]
        assert [item["bot_config_version_id"] for item in decisions] == [
            dispatched["config_a1"],
            dispatched["config_a2"],
        ]
        assert [item["bot_config_version_id"] for item in decisions] == [
            seeded["config_a1"],
            seeded["config_a2"],
        ]
        assert dispatched["exclusions"] == [[seeded["bot_a3"], "BOT_CONFIG_NOT_PUBLISHED"]]
        assert {item["status"] for item in decisions} == {"CANDIDATE"}
        assert len({item["candidate_id"] for item in decisions}) == 2
        assert len({item["idempotency_key"] for item in decisions}) == 2
        assert run_probe("verify", seeded | dispatched) == {"verified": True}
        assert run_probe("verify_rls", seeded | dispatched, service="db-provisioner") == {
            "verified": True
        }
        # MB05.8: poison job không chặn job sau, backoff rồi DEAD + audit; exclusion lưu bền.
        assert run_probe("pause_controls", seeded, service="db-provisioner") == {"paused": True}
        queue = run_probe("runtime_queue", seeded, service="trading-runtime")
        assert queue["first_round"] == [True], queue
        assert queue["second_round"] == 0
        assert queue["after_dead"] == 0
        assert queue["exclusions"] == sorted(
            [[seeded["bot_a1"], "BOT_PAUSED"], [seeded["bot_a3"], "BOT_DISABLED"]]
        ), queue
        verified = run_probe("verify_queue", seeded | queue)
        assert verified["poison"] == ["DEAD", 2, "RUNTIME_ERROR"], verified
        assert verified["healthy"] == "COMPLETED"
        assert verified["a1_exclusion"] == "BOT_PAUSED"
        actions = [(row[0], row[1], row[2]) for row in verified["audits"]]
        assert ("bot.decision_job.dead", queue["poison_job_id"], "RUNTIME_ERROR") in actions
        excluded = [row for row in actions if row[0] == "bot.fanout.excluded"]
        # Pha dispatch (I3: recorder bắt buộc) đã audit A3 chưa publish; pha queue audit đổi mã.
        assert sorted((row[1], row[2]) for row in excluded) == sorted(
            [
                (seeded["bot_a3"], "BOT_CONFIG_NOT_PUBLISHED"),
                (seeded["bot_a1"], "BOT_PAUSED"),
                (seeded["bot_a3"], "BOT_DISABLED"),
            ]
        )
        guard = compose(
            "run",
            "--rm",
            "--no-deps",
            "migrator",
            "alembic",
            "downgrade",
            "d2b4f6a8c1e3",
            success=False,
        )
        # WP-06 đặt rollback floor ở revision hiện hành; kiểm tra từ chối an toàn
        # thay vì giả lập downgrade xuyên qua nhiều thế hệ migration.
        assert "WP06_SCORING_SEED_DOWNGRADE_UNSUPPORTED" in guard.stderr
        compose("run", "--rm", "--no-deps", "migrator", "alembic", "check")
    finally:
        compose("down", "--volumes", "--remove-orphans")
