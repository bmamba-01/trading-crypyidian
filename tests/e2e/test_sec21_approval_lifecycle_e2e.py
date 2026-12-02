"""PostgreSQL Compose E2E cho SEC-21/Task2 (CRY-471): lifecycle, concurrency & revocation."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from scripts.docker_image import build_image_reference


def test_sec21_approval_lifecycle_and_invariants_e2e() -> None:
    """Compose Postgres E2E: happy path, concurrent winner, stale 409, legacy & revocation."""
    repo_root = Path(__file__).resolve().parents[2]
    compose_file = repo_root / "compose.yaml"
    project_name = f"crypidian-sec21-s2-{uuid4().hex[:10]}"
    image = build_image_reference(repo_root)
    env = os.environ.copy()
    env["APP_IMAGE"] = image
    env["CRYPIDIAN_APP_IMAGE"] = image
    env["COMPOSE_PROJECT_NAME"] = project_name

    # Rebuild image với code mới nhất (approvals.py, approval_requests.py, approval_service.py).
    subprocess.run(
        ["docker", "build", "-t", image, "."],
        cwd=repo_root,
        check=True,
    )
    subprocess.run(
        [sys.executable, str(repo_root / "scripts/prepare_local_secrets.py")],
        cwd=repo_root,
        check=True,
    )

    base_cmd = [
        "docker",
        "compose",
        "--profile",
        "paper",
        "--project-name",
        project_name,
        "-f",
        str(compose_file),
    ]

    lifecycle_script = """
import asyncio, os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from trading_bot.adapters.database.engine import create_database_engine, database_url_from_secret
from trading_bot.adapters.database.repositories.approval_requests import ApprovalRequestRepository
from trading_bot.admin.approval_service import ApprovalError, ApprovalService, ApprovalTarget
from trading_bot.application.outbox import UnitOfWork
from trading_bot.auth.action_challenge import ActionChallengeService, StepUpProof
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.security import TotpManager
from trading_bot.domain.approvals import LEGACY_UNBOUND_HASH, ApprovalDecision, ApprovalStatus


class _InlineSecretProvider:
    def resolve_mfa_secret(self, workspace_id, reference):
        return reference

async def main():
    url = database_url_from_secret(
        username=os.environ["TRADING_BOT_DATABASE_USER"],
        password_file=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]),
        host=os.environ.get("TRADING_BOT_DATABASE_HOST", "postgres"),
        database=os.environ.get("TRADING_BOT_DATABASE_NAME", "crypidian"),
    )
    engine = create_database_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    ws = uuid4()
    u1, u2 = uuid4(), uuid4()
    m1, m2 = uuid4(), uuid4()
    sess2 = uuid4()
    totp = TotpManager()
    totp_secret = totp.generate_secret()
    now = datetime.now(UTC)

    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO workspace (id, slug, name, mode, status) "
                "VALUES (:id, :slug, 'SEC21 Lifecycle WS', 'PAPER', 'ACTIVE')"
            ),
            {"id": ws, "slug": f"sec21-lc-{ws.hex[:6]}"},
        )
        await conn.execute(
            text(
                "INSERT INTO user_account (id, email_normalized, password_hash, status) "
                "VALUES (:u1, 'maker@t.local', 'x', 'ACTIVE'), "
                "(:u2, 'checker@t.local', 'x', 'ACTIVE')"
            ),
            {"u1": u1, "u2": u2},
        )
        await conn.execute(
            text(
                "INSERT INTO user_membership (id, workspace_id, user_id, status) "
                "VALUES (:m1, :ws, :u1, 'ACTIVE'), (:m2, :ws, :u2, 'ACTIVE')"
            ),
            {"m1": m1, "m2": m2, "ws": ws, "u1": u1, "u2": u2},
        )
        await conn.execute(
            text("SELECT set_config('app.workspace_id', :ws, true)"),
            {"ws": str(ws)},
        )
        await conn.execute(
            text(
                "INSERT INTO role_binding (id, workspace_id, membership_id, role) "
                "VALUES (:r1, :ws, :m1, 'strategy_admin'), (:r2, :ws, :m2, 'owner')"
            ),
            {"r1": uuid4(), "r2": uuid4(), "ws": ws, "m1": m1, "m2": m2},
        )
        await conn.execute(
            text(
                "INSERT INTO session "
                "(id, workspace_id, membership_id, token_hash, mfa_verified_at, expires_at) "
                "VALUES (:sid, :ws, :m2, :th, :now, :exp)"
            ),
            {
                "sid": sess2,
                "ws": ws,
                "m2": m2,
                "th": f"hash-{sess2.hex}",
                "now": now,
                "exp": now + timedelta(hours=2),
            },
        )
        await conn.execute(
            text(
                "INSERT INTO mfa_factor "
                "(id, workspace_id, membership_id, factor_type, secret_reference, verified_at) "
                "VALUES (:fid, :ws, :m2, 'TOTP', :sec, :now)"
            ),
            {"fid": uuid4(), "ws": ws, "m2": m2, "sec": totp_secret, "now": now},
        )

    maker = Principal(
        user_id=u1,
        membership_id=m1,
        workspace_id=ws,
        roles=frozenset({Role.STRATEGY_ADMIN}),
        mfa_verified_at=now,
        mfa_method=MfaMethod.TOTP,
        session_id=uuid4(),
    )
    checker = Principal(
        user_id=u2,
        membership_id=m2,
        workspace_id=ws,
        roles=frozenset({Role.OWNER}),
        mfa_verified_at=now,
        mfa_method=MfaMethod.TOTP,
        session_id=sess2,
    )

    clock_now = [now]
    challenge_svc = ActionChallengeService(
        sessions, _InlineSecretProvider(), clock=lambda: clock_now[0]
    )
    approval_svc = ApprovalService(
        sessions, clock=lambda: clock_now[0], action_challenge_service=challenge_svc
    )

    # 1. Happy path với SEC-20 challenge thật trong Postgres
    t1 = ApprovalTarget(
        action="settings.publish",
        subject_type="workspace_settings_version",
        subject_id=uuid4(),
        expected_revision=1,
        payload={"max_leverage": 7},
    )
    req1 = await approval_svc.create_request(maker, t1, "Tăng leverage vòng 1")
    step_up_payload = {
        "approval_id": str(req1.id),
        "decision": ApprovalDecision.APPROVE.value,
        "payload_hash": req1.payload_hash,
    }
    ch1 = await challenge_svc.create_challenge(
        checker, action="settings.publish", payload=step_up_payload
    )
    code1 = totp.code_at(totp_secret, clock_now[0])
    approved1 = await approval_svc.decide_request(
        checker,
        req1.id,
        ApprovalDecision.APPROVE,
        "OK",
        step_up=StepUpProof(challenge_id=ch1.challenge_id, code=code1),
    )
    assert approved1.status == ApprovalStatus.APPROVED.value

    async with UnitOfWork(sessions, workspace_id=ws, actor_membership_id=m1) as unit:
        consumed1 = await approval_svc.consume_request(
            unit.session, maker, req1.id, "settings.publish", t1, 1
        )
        assert consumed1.status == ApprovalStatus.CONSUMED.value

    # 2. Concurrent consume -> đúng 1 winner
    clock_now[0] = clock_now[0] + timedelta(seconds=35)
    t2 = ApprovalTarget(
        action="settings.publish",
        subject_type="workspace_settings_version",
        subject_id=uuid4(),
        expected_revision=2,
        payload={"max_leverage": 9},
    )
    req2 = await approval_svc.create_request(maker, t2, "Test race")
    ch2 = await challenge_svc.create_challenge(
        checker,
        action="settings.publish",
        payload={
            "approval_id": str(req2.id),
            "decision": ApprovalDecision.APPROVE.value,
            "payload_hash": req2.payload_hash,
        },
    )
    code2 = totp.code_at(totp_secret, clock_now[0])
    await approval_svc.decide_request(
        checker,
        req2.id,
        ApprovalDecision.APPROVE,
        "OK",
        step_up=StepUpProof(challenge_id=ch2.challenge_id, code=code2),
    )

    async def _try_consume():
        async with UnitOfWork(sessions, workspace_id=ws, actor_membership_id=m1) as unit:
            return await approval_svc.consume_request(
                unit.session, maker, req2.id, "settings.publish", t2, 2
            )

    results = await asyncio.gather(_try_consume(), _try_consume(), return_exceptions=True)
    winners = [r for r in results if not isinstance(r, BaseException)]
    losers = [r for r in results if isinstance(r, ApprovalError) and r.status_code == 409]
    assert len(winners) == 1, f"Expected 1 winner, got {results}"
    assert len(losers) == 1, f"Expected 1 loser 409, got {results}"

    # 3. Stale commit bền vững trước 409
    clock_now[0] = clock_now[0] + timedelta(seconds=35)
    t3 = ApprovalTarget(
        action="settings.publish",
        subject_type="workspace_settings_version",
        subject_id=uuid4(),
        expected_revision=5,
        payload={"max_leverage": 6},
    )
    req3 = await approval_svc.create_request(maker, t3, "Test stale")
    ch3 = await challenge_svc.create_challenge(
        checker,
        action="settings.publish",
        payload={
            "approval_id": str(req3.id),
            "decision": ApprovalDecision.APPROVE.value,
            "payload_hash": req3.payload_hash,
        },
    )
    code3 = totp.code_at(totp_secret, clock_now[0])
    await approval_svc.decide_request(
        checker,
        req3.id,
        ApprovalDecision.APPROVE,
        "OK",
        step_up=StepUpProof(challenge_id=ch3.challenge_id, code=code3),
    )

    stale_caught = False
    try:
        async with UnitOfWork(sessions, workspace_id=ws, actor_membership_id=m1) as unit:
            await approval_svc.consume_request(
                unit.session, maker, req3.id, "settings.publish", t3, 999
            )
    except ApprovalError as err:
        stale_caught = err.status_code == 409 and err.code == "APPROVAL_STALE"
    assert stale_caught, "Expected 409 APPROVAL_STALE"

    async with UnitOfWork(sessions, workspace_id=ws, actor_membership_id=m1) as unit:
        repo = ApprovalRequestRepository(unit)
        persisted = await repo.get_by_id(workspace_id=ws, approval_id=req3.id)
        assert persisted is not None and persisted.status == ApprovalStatus.STALE.value

    # 4. Legacy unbound bị từ chối
    legacy_id = uuid4()
    legacy_subject = uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "SELECT set_config('app.workspace_id', :ws, true), "
                "set_config('app.membership_id', :m1, true)"
            ),
            {"ws": str(ws), "m1": str(m1)},
        )
        await conn.execute(
            text(
                "INSERT INTO approval_request "
                "(id, workspace_id, action, environment, subject_type, subject_id, "
                "canonical_payload, payload_hash, schema_version, required_approvals, "
                "requested_by, requested_by_user_id, decided_by, decided_by_user_id, "
                "status, reason, decided_at) "
                "VALUES (:id, :ws, 'settings.publish', 'PAPER', "
                "'workspace_settings_version', :sid, '{}'::jsonb, :ph, 1, 1, "
                ":m1, :u1, :m2, :u2, 'APPROVED', 'legacy', :now)"
            ),
            {
                "id": legacy_id,
                "ws": ws,
                "sid": legacy_subject,
                "ph": LEGACY_UNBOUND_HASH,
                "m1": m1,
                "u1": u1,
                "m2": m2,
                "u2": u2,
                "now": now,
            },
        )
    legacy_caught = False
    try:
        async with UnitOfWork(sessions, workspace_id=ws, actor_membership_id=m1) as unit:
            await approval_svc.consume_request(
                unit.session, maker, legacy_id, "settings.publish", legacy_subject, None
            )
    except ApprovalError as err:
        legacy_caught = err.status_code == 409 and err.code == "APPROVAL_LEGACY_UNBOUND"
    assert legacy_caught, "Expected legacy unbound rejection"

    # 5. Revocation trước consume bị chặn
    clock_now[0] = clock_now[0] + timedelta(seconds=35)
    t4 = ApprovalTarget(
        action="settings.publish",
        subject_type="workspace_settings_version",
        subject_id=uuid4(),
        expected_revision=10,
        payload={"max_leverage": 8},
    )
    req4 = await approval_svc.create_request(maker, t4, "Test revoke")
    ch4 = await challenge_svc.create_challenge(
        checker,
        action="settings.publish",
        payload={
            "approval_id": str(req4.id),
            "decision": ApprovalDecision.APPROVE.value,
            "payload_hash": req4.payload_hash,
        },
    )
    code4 = totp.code_at(totp_secret, clock_now[0])
    await approval_svc.decide_request(
        checker,
        req4.id,
        ApprovalDecision.APPROVE,
        "OK",
        step_up=StepUpProof(challenge_id=ch4.challenge_id, code=code4),
    )
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE user_membership SET status = 'REVOKED' WHERE id = :m2"),
            {"m2": m2},
        )
    revoke_caught = False
    try:
        async with UnitOfWork(sessions, workspace_id=ws, actor_membership_id=m1) as unit:
            await approval_svc.consume_request(
                unit.session, maker, req4.id, "settings.publish", t4, 10
            )
    except ApprovalError as err:
        revoke_caught = err.status_code == 403 and err.code == "APPROVAL_CHECKER_REVOKED"
    assert revoke_caught, "Expected APPROVAL_CHECKER_REVOKED"

    async with engine.begin() as conn:
        await conn.execute(
            text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws)}
        )
        approval_events = (
            await conn.execute(
                text(
                    "SELECT event_type, payload FROM outbox_event "
                    "WHERE workspace_id = :ws AND event_type LIKE 'approval.%'"
                ),
                {"ws": ws},
            )
        ).all()
        event_types = [row.event_type for row in approval_events]
        assert event_types.count("approval.requested") == 4
        assert event_types.count("approval.approved") == 4
        assert event_types.count("approval.consumed") == 2
        assert event_types.count("approval.stale") == 2
        for row in approval_events:
            assert row.payload["workspace_id"] == str(ws)
            assert "payload_hash" not in row.payload and "diff" not in row.payload

    await engine.dispose()
    print("SEC21_LIFECYCLE_E2E_OK")

asyncio.run(main())
"""

    try:
        subprocess.run(
            [*base_cmd, "up", "-d", "postgres"],
            cwd=repo_root,
            env=env,
            check=True,
        )
        subprocess.run(
            [*base_cmd, "run", "--rm", "migrator"],
            cwd=repo_root,
            env=env,
            check=True,
        )
        heads_out = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "migrator",
                "/app/.venv/bin/alembic",
                "heads",
            ],
            cwd=repo_root,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        assert "o1b2c3d4e5f6 (head)" in heads_out.stdout
        assert heads_out.stdout.strip().count("(head)") == 1

        subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "migrator",
                "/app/.venv/bin/alembic",
                "check",
            ],
            cwd=repo_root,
            env=env,
            check=True,
        )

        out = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "migrator",
                "/app/.venv/bin/python",
                "-c",
                lifecycle_script,
            ],
            cwd=repo_root,
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert out.returncode == 0, f"STDOUT:\n{out.stdout}\nSTDERR:\n{out.stderr}"
        assert "SEC21_LIFECYCLE_E2E_OK" in out.stdout
    finally:
        subprocess.run(
            [*base_cmd, "down", "-v", "--remove-orphans"],
            cwd=repo_root,
            env=env,
            check=False,
        )
