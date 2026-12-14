"""Compose E2E cho CRY-237 (WP-01D/member-admin): vòng đời thành viên trên PostgreSQL thật."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from scripts.docker_image import build_image_reference, ensure_image_available

PROBE_BOOTSTRAP = (
    "import json,os,sys;p=json.load(sys.stdin);"
    "os.environ.update(CRY237_STATE=json.dumps(p['state']));"
    "exec(compile(p['code'],'cry237_member_admin_lifecycle.py','exec'),{'__name__':'__main__'})"
)


def test_member_admin_invite_accept_mfa_role_revoke_on_postgres() -> None:
    root = Path(__file__).parents[2]
    subprocess.run(
        [sys.executable, "scripts/prepare_local_secrets.py"],
        check=True,
        cwd=root,
        capture_output=True,
    )
    project = f"crypidian-cry237-{uuid.uuid4().hex[:10]}"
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

    def compose(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            base + list(args),
            cwd=root,
            env=environment,
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
        )
        if result.returncode != 0:
            raise AssertionError(
                f"Compose lệnh {args!r} thất bại:\n{result.stdout}\n{result.stderr}"
            )
        return result

    probe = (root / "tests/e2e/probes/cry237_member_admin_lifecycle.py").read_text(encoding="utf-8")
    workspace_id = str(uuid.uuid4())
    payload = json.dumps(
        {
            "state": {"workspace_id": workspace_id, "slug": f"m237-{workspace_id[:8]}"},
            "code": probe,
        }
    )

    ensure_image_available(root, image)
    try:
        compose("up", "--detach", "--wait", "--wait-timeout", "180", "postgres")
        compose("run", "--rm", "--no-deps", "db-provisioner")
        compose("run", "--rm", "--no-deps", "migrator", "alembic", "upgrade", "head")
        compose("run", "--rm", "--no-deps", "migrator", "alembic", "check")
        result = compose(
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "db-provisioner",
            "python",
            "-c",
            PROBE_BOOTSTRAP,
            stdin=payload,
        )
        data: dict[str, Any] = json.loads(result.stdout.strip().splitlines()[-1])
        expected_true = {
            "owner_real_login_totp",
            "token_not_listed",
            "invite_hash_ttl_audit_no_raw_token",
            "accept_rejects_bad_totp_and_weak_password_without_activation",
            "accept_activates_after_totp_and_blocks_replay",
            "invitee_login_with_totp_owner_access",
            "role_change_effective_next_request",
            "revoked_invitation_cannot_be_accepted",
            "mfa_reset_disables_factor_and_sessions",
            "audit_complete_no_raw_token",
        }
        assert {key for key, value in data.items() if value is True} >= expected_true, data
        assert data["upgrade_without_approval_service_status"] in {200, 409, 503}
    finally:
        subprocess.run(
            [*base, "down", "--volumes", "--remove-orphans"],
            cwd=root,
            env=environment,
            capture_output=True,
            timeout=300,
            check=False,
        )
