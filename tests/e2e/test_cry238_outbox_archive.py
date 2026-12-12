"""PostgreSQL Compose E2E cho CRY-238: archive, retry, tenant scope và telemetry aggregate."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from scripts.docker_image import build_image_reference, ensure_image_available


def test_outbox_archive_uses_runtime_role_and_scoped_telemetry_function() -> None:
    root = Path(__file__).parents[2]
    subprocess.run(
        [sys.executable, "scripts/prepare_local_secrets.py"],
        check=True,
        cwd=root,
        capture_output=True,
    )
    project = f"crypidian-cry238-e2e-{uuid.uuid4().hex[:10]}"
    image = build_image_reference(root)
    workspace_id = uuid.uuid4()
    state: dict[str, str] = {
        "workspace_id": str(workspace_id),
        "other_workspace_id": str(uuid.uuid4()),
        "membership_id": str(uuid.uuid4()),
        "user_id": str(uuid.uuid4()),
        "delivered_event_id": str(uuid.uuid4()),
        "retry_event_id": str(uuid.uuid4()),
        "dead_event_id": str(uuid.uuid4()),
        "unknown_event_id": str(uuid.uuid4()),
        "other_event_id": str(uuid.uuid4()),
    }
    environment = os.environ | {
        "CRYPIDIAN_APP_IMAGE": image,
        "TRADING_BOT_RUNTIME_WORKSPACE_ID": str(workspace_id),
    }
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

    def compose(*args: str) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            base + list(args),
            cwd=root,
            env=environment,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=360,
        )
        if result.returncode != 0:
            raise AssertionError(
                f"Compose {args!r} thất bại:\n{result.stdout[-4000:]}\n{result.stderr[-8000:]}"
            )
        return result

    def run_probe(
        phase: str,
        service: str,
        *,
        report_reader: bool = False,
        runtime_workspace_id: str | None = None,
    ) -> dict[str, Any]:
        args = [
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "--volume",
            f"{root / 'tests'}:/e2e-tests:ro",
            "--volume",
            f"{root / 'src/trading_bot'}:/app/src/trading_bot:ro",
            "--volume",
            f"{root / 'migrations'}:/app/migrations:ro",
            "--volume",
            f"{root / '.secrets'}:/run/secrets:ro",
            "-e",
            f"CRY238_PHASE={phase}",
            "-e",
            f"CRY238_STATE={json.dumps(state)}",
        ]
        if report_reader:
            args.extend(
                [
                    "-e",
                    "TRADING_BOT_DATABASE_USER=crypidian_admin_report_reader",
                    "-e",
                    "TRADING_BOT_DATABASE_PASSWORD_FILE="
                    "/run/secrets/database_admin_report_reader_password",
                ]
            )
        if runtime_workspace_id is not None:
            args.extend(["-e", f"TRADING_BOT_RUNTIME_WORKSPACE_ID={runtime_workspace_id}"])
        result = compose(
            *args,
            service,
            "python",
            "/e2e-tests/e2e/probes/cry238_outbox_archive.py",
        )
        return json.loads(result.stdout.strip().splitlines()[-1])

    ensure_image_available(root, image)
    try:
        compose("up", "--detach", "--wait", "--wait-timeout", "180", "postgres")
        compose("run", "--rm", "--no-deps", "db-provisioner")
        compose("run", "--rm", "--no-deps", "migrator", "alembic", "upgrade", "head")
        heads = compose("run", "--rm", "--no-deps", "migrator", "alembic", "heads")
        assert heads.stdout.count("(head)") == 1
        assert "162d9cad5812 (head)" in heads.stdout
        compose(
            "run",
            "--rm",
            "--no-deps",
            "migrator",
            "alembic",
            "downgrade",
            "t3c4d5e6f7a8",
        )
        compose("run", "--rm", "--no-deps", "migrator", "alembic", "upgrade", "head")
        compose("run", "--rm", "--no-deps", "migrator", "alembic", "check")

        acl = run_probe("acl", "migrator")
        assert acl == {
            "admin_exec": True,
            "reader_exec": True,
            "telemetry_attempts": True,
            "telemetry_payload": False,
            "definer": True,
            "owner": "crypidian_outbox_telemetry_owner",
        }
        assert run_probe("seed", "migrator")["seeded"] is True
        assert run_probe("seed_owner_membership", "admin-web")["owner_membership_seeded"] is True
        assert run_probe("seed_workspace_events", "trading-runtime")["events_seeded"] is True
        assert (
            run_probe(
                "seed_foreign_workspace_event",
                "trading-runtime",
                runtime_workspace_id=state["other_workspace_id"],
            )["events_seeded"]
            is True
        )

        runtime = run_probe("runtime", "trading-runtime")
        assert runtime["first"] == {
            "claimed": 2,
            "archived": 1,
            "retried": 1,
            "dead_lettered": 1,
        }
        assert runtime["second"] == {"claimed": 1, "archived": 1, "receipts_created": 1}
        assert runtime["foreign_event_hidden"] is True
        assert runtime["breaker_lag_seconds"] > 0
        statuses = runtime["statuses"]
        assert statuses[state["delivered_event_id"]][0] == "DELIVERED"
        assert statuses[state["retry_event_id"]] == ["DELIVERED", 2]
        assert statuses[state["dead_event_id"]][0] == "DEAD"
        assert statuses[state["unknown_event_id"]][0] == "PENDING"
        assert len(runtime["receipt_ids"]) == 2

        telemetry = run_probe("telemetry", "migrator", report_reader=True)
        assert telemetry["cross_workspace_denied"] is True
        assert telemetry["stats"]["pending"] == 1
        assert telemetry["stats"]["unconsumed_pending"] == 1
        assert telemetry["stats"]["dead_lettered"] == 1
        assert telemetry["stats"]["retrying"] == 0
        assert telemetry["stats"]["processing"] == 0
        assert telemetry["stats"]["oldest"] is not None

        admin_telemetry = run_probe("telemetry", "admin-web")
        assert admin_telemetry["cross_workspace_denied"] is True
        assert admin_telemetry["stats"]["pending"] == 1
        assert admin_telemetry["stats"]["unconsumed_pending"] == 1
        assert admin_telemetry["stats"]["oldest"] is not None
    finally:
        subprocess.run(
            [*base, "down", "--volumes", "--remove-orphans"],
            cwd=root,
            env=environment,
            capture_output=True,
            timeout=300,
            check=False,
        )
