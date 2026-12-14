"""Compose E2E đua quyền trên bundle replay v5 (CRY-427).

Khôi phục coverage mất khi kịch bản source-item WP05 thành fail-closed (memory 15/11/2026):

1. Scope matrix: policy QA hợp lệ nhưng hẹp hơn bundle phải bị từ chối cho symbol, interval,
   hai biên ngày, purpose, output, derived-use và retention; không ghi training receipt.
2. Consumer-first: evaluator authorize EVALUATION và giữ khóa nguồn; writer revoke phải chờ
   khóa (≥ 2 s), sau đó consumer mới bị từ chối bằng token hiện hành.
3. Writer-first: writer giữ khóa rồi revoke; builder authorize TRAINING bị chặn trong lúc chờ
   (≥ 2 s) và sau commit thấy policy đã thu hồi → từ chối, không trả receipt.
4. Retention: license mới có `max_retention_days` hữu hạn → gate từ chối
   `WP06_TRAINING_REPLAY_SCOPE_NOT_COVERED` (chưa có lifecycle xóa, spec 2026-11-13).
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import time
import uuid
from pathlib import Path

from scripts.docker_image import build_image_reference, ensure_image_available

from tests.e2e.test_wp06_source_pinned_replay_persistence import _compose_probe

PINNED_PROBE = "/e2e-tests/e2e/probes/wp06_source_pinned_replay_persistence.py"
RACE_PROBE = "/e2e-tests/e2e/probes/wp06_replay_rights_race.py"
PROFILES = (
    "--profile",
    "paper",
    "--profile",
    "learning",
    "--profile",
    "learning-proof",
    "--profile",
    "signal-producer",
)


def test_replay_rights_scope_matrix_lock_races_and_retention_fail_closed() -> None:
    root = Path(__file__).parents[2]
    subprocess.run(
        [sys.executable, "scripts/prepare_local_secrets.py"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    project = f"crypidian-wp06-replay-race-{uuid.uuid4().hex[:10]}"
    image = build_image_reference(root)
    environment = os.environ | {"CRYPIDIAN_APP_IMAGE": image}
    image_created = ensure_image_available(root, image)
    volume = f"{root / 'tests'}:/e2e-tests:ro"

    def compose(*args):
        return _compose_probe(root, project, environment, *args)

    def probe_args(service, script, workspace, values, *extra):
        arguments = ["run", "--rm", "--no-deps", "-T", "--volume", volume]
        arguments += ["-e", f"CRYPIDIAN_E2E_WORKSPACE_ID={workspace}"]
        for key, value in values.items():
            arguments += ["-e", f"{key}={value}"]
        return [*arguments, service, "python", script, *extra]

    def run_json(service, script, workspace, values=None, *extra):
        result = compose(*probe_args(service, script, workspace, values or {}, *extra))
        return json.loads(result.stdout.strip().splitlines()[-1])

    def spawn(service, workspace, values):
        command = [
            "docker",
            "compose",
            *PROFILES,
            "--project-name",
            project,
            "-f",
            "compose.yaml",
            *probe_args(service, RACE_PROBE, workspace, values),
        ]
        return subprocess.Popen(
            command,
            cwd=root,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def wait_sentinel(process, sentinel, timeout=120.0):
        assert process.stdout is not None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            readable, _, _ = select.select([process.stdout], [], [], 1.0)
            if readable:
                line = process.stdout.readline()
                if line.strip() == sentinel:
                    return
                if not line and process.poll() is not None:
                    break
        raise AssertionError(f"Không thấy {sentinel}: {process.stderr.read()[-4000:]}")

    def finish(process):
        stdout, stderr = process.communicate(timeout=180)
        assert process.returncode == 0, (stdout[-2000:], stderr[-6000:])
        return json.loads(stdout.strip().splitlines()[-1])

    def seed(workspace):
        state = run_json("db-provisioner", PINNED_PROBE, workspace, None, "--scorer-seed")
        assert state["qa_provider"] == "CRYPIDIAN_FIRST_PARTY_QA"
        return state["bundle_hash"]

    try:
        compose("up", "--detach", "--wait", "postgres")
        compose("run", "--rm", "--no-deps", "db-provisioner")
        compose("run", "--rm", "--no-deps", "migrator", "alembic", "upgrade", "head")

        # Mỗi policy scope hẹp vẫn có identity/evidence hợp lệ, nhưng phải chặn cùng một bundle.
        matrix_workspace = str(uuid.uuid4())
        matrix_bundle = seed(matrix_workspace)
        baseline = run_json(
            "candidate-proof-builder",
            RACE_PROBE,
            matrix_workspace,
            {
                "WP06_RACE_PHASE": "consumer-hold",
                "WP06_RACE_OPERATION": "training",
                "WP06_RACE_HOLD_SECONDS": "0",
                "WP06_RACE_BUNDLE_HASH": matrix_bundle,
            },
        )
        assert baseline["authorized_receipts"] >= 1, baseline
        scope_matrix: dict[str, bool] = {}
        for dimension in (
            "symbols",
            "intervals",
            "data_start",
            "data_end",
            "purpose",
            "outputs",
            "derived_use",
            "retention",
        ):
            relicense = run_json(
                "db-provisioner",
                RACE_PROBE,
                matrix_workspace,
                {
                    "WP06_RACE_PHASE": "relicense-scope-variant",
                    "WP06_RACE_SCOPE_VARIANT": dimension,
                },
            )
            assert relicense["scope_variant"] == dimension, relicense
            denied = run_json(
                "candidate-proof-builder",
                RACE_PROBE,
                matrix_workspace,
                {
                    "WP06_RACE_PHASE": "consumer-denied",
                    "WP06_RACE_OPERATION": "training",
                    "WP06_RACE_BUNDLE_HASH": matrix_bundle,
                },
            )
            expected_denial = (
                "WP06_TRAINING_REPLAY_CURRENT_POLICY_DENIED"
                if dimension == "purpose"
                else "WP06_TRAINING_REPLAY_SCOPE_NOT_COVERED"
            )
            scope_matrix[dimension] = denied["denied_token"] == expected_denial
        assert scope_matrix == {
            "symbols": True,
            "intervals": True,
            "data_start": True,
            "data_end": True,
            "purpose": True,
            "outputs": True,
            "derived_use": True,
            "retention": True,
        }, scope_matrix
        assert run_json(
            "db-provisioner",
            RACE_PROBE,
            matrix_workspace,
            {"WP06_RACE_PHASE": "training-receipt-count"},
        ) == {"training_receipt_count": 0}

        # 1) Consumer-first: evaluator giữ khóa nguồn; revoke phải chờ, sau đó bị từ chối.
        consumer_ws = str(uuid.uuid4())
        bundle = seed(consumer_ws)
        holder = spawn(
            "learning-evaluator",
            consumer_ws,
            {
                "WP06_RACE_PHASE": "consumer-hold",
                "WP06_RACE_OPERATION": "evaluation",
                "WP06_RACE_BUNDLE_HASH": bundle,
                "WP06_RACE_HOLD_SECONDS": "15",
            },
        )
        # Giữ khóa 15 s: riêng khởi động container bên kia đã mất vài giây.
        wait_sentinel(holder, "WP06_REPLAY_CONSUMER_LOCK_HELD")
        revoked = run_json(
            "db-provisioner", RACE_PROBE, consumer_ws, {"WP06_RACE_PHASE": "writer-revoke"}
        )
        held = finish(holder)
        assert held["authorized_receipts"] >= 1
        assert revoked["revoked"] is True
        assert revoked["lock_wait_seconds"] >= 2.0, revoked
        denied = run_json(
            "learning-evaluator",
            RACE_PROBE,
            consumer_ws,
            {
                "WP06_RACE_PHASE": "consumer-denied",
                "WP06_RACE_OPERATION": "evaluation",
                "WP06_RACE_BUNDLE_HASH": bundle,
            },
        )
        assert denied["denied_token"] == "WP06_TRAINING_REPLAY_CURRENT_POLICY_DENIED", denied

        # 2) Writer-first: writer giữ khóa rồi revoke; builder chờ, sau commit bị từ chối.
        writer_ws = str(uuid.uuid4())
        bundle = seed(writer_ws)
        writer = spawn(
            "db-provisioner",
            writer_ws,
            {
                "WP06_RACE_PHASE": "writer-revoke",
                "WP06_RACE_WRITER_FIRST": "1",
                "WP06_RACE_HOLD_SECONDS": "15",
            },
        )
        wait_sentinel(writer, "WP06_REPLAY_WRITER_LOCK_HELD")
        blocked = run_json(
            "candidate-proof-builder",
            RACE_PROBE,
            writer_ws,
            {
                "WP06_RACE_PHASE": "consumer-denied",
                "WP06_RACE_OPERATION": "training",
                "WP06_RACE_BUNDLE_HASH": bundle,
            },
        )
        assert finish(writer)["revoked"] is True
        assert blocked["denied_token"] == "WP06_TRAINING_REPLAY_CURRENT_POLICY_DENIED", blocked
        assert blocked["elapsed_seconds"] >= 2.0, blocked

        # 3) Retention hữu hạn: license mới vẫn đủ purpose nhưng gate TRAINING từ chối scope.
        retention_ws = str(uuid.uuid4())
        bundle = seed(retention_ws)
        assert run_json(
            "db-provisioner",
            RACE_PROBE,
            retention_ws,
            {"WP06_RACE_PHASE": "relicense-retention", "WP06_RACE_RETENTION_DAYS": "30"},
        ) == {"relicensed_retention_days": 30}
        retention = run_json(
            "candidate-proof-builder",
            RACE_PROBE,
            retention_ws,
            {
                "WP06_RACE_PHASE": "consumer-denied",
                "WP06_RACE_OPERATION": "training",
                "WP06_RACE_BUNDLE_HASH": bundle,
            },
        )
        assert retention["denied_token"] == "WP06_TRAINING_REPLAY_SCOPE_NOT_COVERED", retention

        # 4) Multi-scenario revoke giữa execution/persistence: evaluation pass -> proof hold
        #    gặp writer revoke -> cả candidate_test_proof và training đều bị từ chối.
        multi_ws = str(uuid.uuid4())
        bundle = seed(multi_ws)
        eval_ok = run_json(
            "learning-evaluator",
            RACE_PROBE,
            multi_ws,
            {
                "WP06_RACE_PHASE": "consumer-hold",
                "WP06_RACE_OPERATION": "evaluation",
                "WP06_RACE_HOLD_SECONDS": "0",
                "WP06_RACE_BUNDLE_HASH": bundle,
            },
        )
        assert eval_ok["authorized_receipts"] >= 1, eval_ok
        proof_holder = spawn(
            "candidate-proof-builder",
            multi_ws,
            {
                "WP06_RACE_PHASE": "consumer-hold",
                "WP06_RACE_OPERATION": "candidate_test_proof",
                "WP06_RACE_BUNDLE_HASH": bundle,
                "WP06_RACE_HOLD_SECONDS": "15",
            },
        )
        wait_sentinel(proof_holder, "WP06_REPLAY_CONSUMER_LOCK_HELD")
        multi_revoked = run_json(
            "db-provisioner", RACE_PROBE, multi_ws, {"WP06_RACE_PHASE": "writer-revoke"}
        )
        proof_held = finish(proof_holder)
        assert proof_held["authorized_receipts"] >= 1
        assert multi_revoked["revoked"] is True
        assert multi_revoked["lock_wait_seconds"] >= 2.0, multi_revoked
        for service, op_name in (
            ("candidate-proof-builder", "candidate_test_proof"),
            ("candidate-proof-builder", "training"),
        ):
            op_denied = run_json(
                service,
                RACE_PROBE,
                multi_ws,
                {
                    "WP06_RACE_PHASE": "consumer-denied",
                    "WP06_RACE_OPERATION": op_name,
                    "WP06_RACE_BUNDLE_HASH": bundle,
                },
            )
            assert op_denied["denied_token"] == "WP06_TRAINING_REPLAY_CURRENT_POLICY_DENIED", (
                op_name,
                op_denied,
            )
        assert run_json(
            "db-provisioner",
            RACE_PROBE,
            multi_ws,
            {"WP06_RACE_PHASE": "training-receipt-count"},
        ) == {"training_receipt_count": 0}

        # 5) Policy shrink khi quyền hợp lệ đang được sử dụng: writer chờ lock rồi thu hẹp
        #    symbols -> các consumer sau đó bị từ chối SCOPE_NOT_COVERED, không ghi receipt.
        shrink_ws = str(uuid.uuid4())
        bundle = seed(shrink_ws)
        shrink_holder = spawn(
            "learning-evaluator",
            shrink_ws,
            {
                "WP06_RACE_PHASE": "consumer-hold",
                "WP06_RACE_OPERATION": "evaluation",
                "WP06_RACE_BUNDLE_HASH": bundle,
                "WP06_RACE_HOLD_SECONDS": "15",
            },
        )
        wait_sentinel(shrink_holder, "WP06_REPLAY_CONSUMER_LOCK_HELD")
        shrunk = run_json(
            "db-provisioner",
            RACE_PROBE,
            shrink_ws,
            {
                "WP06_RACE_PHASE": "relicense-scope-variant",
                "WP06_RACE_SCOPE_VARIANT": "symbols",
            },
        )
        assert finish(shrink_holder)["authorized_receipts"] >= 1
        assert shrunk["scope_variant"] == "symbols"
        assert shrunk["lock_wait_seconds"] >= 2.0, shrunk
        for service, op_name in (
            ("learning-evaluator", "evaluation"),
            ("candidate-proof-builder", "training"),
        ):
            shrink_denied = run_json(
                service,
                RACE_PROBE,
                shrink_ws,
                {
                    "WP06_RACE_PHASE": "consumer-denied",
                    "WP06_RACE_OPERATION": op_name,
                    "WP06_RACE_BUNDLE_HASH": bundle,
                },
            )
            assert shrink_denied["denied_token"] == "WP06_TRAINING_REPLAY_SCOPE_NOT_COVERED", (
                op_name,
                shrink_denied,
            )
        assert run_json(
            "db-provisioner",
            RACE_PROBE,
            shrink_ws,
            {"WP06_RACE_PHASE": "training-receipt-count"},
        ) == {"training_receipt_count": 0}
    finally:
        compose("down", "--volumes", "--remove-orphans")
        if image_created:
            subprocess.run(
                ["docker", "image", "rm", image], capture_output=True, check=True, timeout=120
            )
