"""Compose PostgreSQL E2E cho SEC-21 Task 7: runtime release, mode policy và flatten."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from scripts.docker_image import build_image_reference

from tests.e2e.compose_test_seed import database_admin_seed_options


def test_sec21_runtime_approval_e2e() -> None:
    """Compose Postgres E2E: pause/kill fast path, release/resume, flatten & snapshot drift."""
    repo_root = Path(__file__).resolve().parents[2]
    compose_file = repo_root / "compose.yaml"
    project_name = f"crypidian-sec21-s7-{uuid4().hex[:10]}"
    image = build_image_reference(repo_root)
    env = os.environ.copy()
    env["APP_IMAGE"] = image
    env["CRYPIDIAN_APP_IMAGE"] = image
    env["COMPOSE_PROJECT_NAME"] = project_name

    subprocess.run(["docker", "build", "-t", image, "."], cwd=repo_root, check=True)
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

    seed_script = """
import asyncio, json, os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4
from sqlalchemy import text

from trading_bot.adapters.database.engine import create_database_engine, database_url_from_secret
from trading_bot.auth.security import TotpManager

async def main():
    url = database_url_from_secret(
        username=os.environ["TRADING_BOT_DATABASE_USER"],
        password_file=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]),
        host=os.environ.get("TRADING_BOT_DATABASE_HOST", "postgres"),
        database=os.environ.get("TRADING_BOT_DATABASE_NAME", "crypidian"),
    )
    engine = create_database_engine(url)
    ws = uuid4()
    u1, u2 = uuid4(), uuid4()
    m1, m2 = uuid4(), uuid4()
    sess2 = uuid4()
    account_id = uuid4()
    totp_secret = TotpManager().generate_secret()
    now = datetime.now(UTC)

    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO workspace (id, slug, name, mode, status) "
                "VALUES (:w1, :s1, 'SEC21 Runtime WS', 'PAPER', 'ACTIVE')"
            ),
            {"w1": ws, "s1": f"sec21-rt-{ws.hex[:6]}"},
        )
        await conn.execute(
            text(
                "INSERT INTO user_account (id, email_normalized, password_hash, status) "
                "VALUES (:u1, 'o1@rt7.local', 'x', 'ACTIVE'), "
                "(:u2, 'ra@rt7.local', 'x', 'ACTIVE')"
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
            text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws)}
        )
        await conn.execute(
            text(
                "INSERT INTO role_binding (id, workspace_id, membership_id, role) "
                "VALUES (:r1, :ws, :m1, 'owner'), (:r2, :ws, :m2, 'risk_admin')"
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
                "sid": sess2, "ws": ws, "m2": m2,
                "th": f"hash-{sess2.hex}", "now": now, "exp": now + timedelta(hours=2),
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
        await conn.execute(
            text(
                "INSERT INTO trading_account "
                "(id, workspace_id, name, venue, mode, environment, status, max_notional) "
                "VALUES (:a1, :ws, 'Bot RT1', 'binance_usdm', 'PAPER', 'local', 'ENABLED', 500)"
            ),
            {"a1": account_id, "ws": ws},
        )
        q = text(
            "SELECT id FROM bot_instance "
            "WHERE workspace_id = :ws AND trading_account_id = :aid"
        )
        bot_id = (await conn.execute(q, {"ws": ws, "aid": account_id})).scalar_one()
    await engine.dispose()
    print("SEED_JSON:" + json.dumps({
        "ws": str(ws), "u1": str(u1), "u2": str(u2),
        "m1": str(m1), "m2": str(m2), "sess2": str(sess2),
        "account_id": str(account_id), "bot_id": str(bot_id),
        "totp_secret": totp_secret,
    }))

asyncio.run(main())
"""

    e2e_script = """
import asyncio, json, os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from trading_bot.adapters.database.engine import create_database_engine, database_url_from_secret
from trading_bot.admin.approval_service import ApprovalError, ApprovalService, ApprovalTarget
from trading_bot.application.bot_operations import BotOperationsService
from trading_bot.application.flatten_all import FlattenAllError, FlattenAllService
from trading_bot.application.outbox import UnitOfWork
from trading_bot.auth.action_challenge import ActionChallengeService, StepUpProof
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.security import TotpManager
from trading_bot.domain.approvals import (
    ACTION_BOT_RUNTIME_RESUME,
    ACTION_WORKSPACE_FLATTEN_CONFIRM,
    ACTION_WORKSPACE_RUNTIME_RELEASE,
    ApprovalDecision,
    ApprovalStatus,
)
from trading_bot.domain.execution.flatten_all import FlattenBotSnapshot, FlattenSnapshot
from trading_bot.domain.execution.runtime_control import BotEntryState, WorkspaceKillState


class _InlineSecretProvider:
    def resolve_mfa_secret(self, workspace_id, reference):
        return reference


async def main():
    seed = json.loads(os.environ["SEC21_SEED"])
    ws = UUID(seed["ws"])
    u1, u2 = UUID(seed["u1"]), UUID(seed["u2"])
    m1, m2 = UUID(seed["m1"]), UUID(seed["m2"])
    sess2 = UUID(seed["sess2"])
    account_id, bot_id = UUID(seed["account_id"]), UUID(seed["bot_id"])
    totp_secret = seed["totp_secret"]
    totp = TotpManager()
    now = datetime.now(UTC)
    clock_now = [now]

    url = database_url_from_secret(
        username=os.environ["TRADING_BOT_DATABASE_USER"],
        password_file=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]),
        host=os.environ.get("TRADING_BOT_DATABASE_HOST", "postgres"),
        database=os.environ.get("TRADING_BOT_DATABASE_NAME", "crypidian"),
    )
    engine = create_database_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    owner1 = Principal(
        user_id=u1, membership_id=m1, workspace_id=ws,
        roles=frozenset({Role.OWNER}), mfa_verified_at=now,
        mfa_method=MfaMethod.TOTP, session_id=uuid4(),
    )
    risk_admin = Principal(
        user_id=u2, membership_id=m2, workspace_id=ws,
        roles=frozenset({Role.RISK_ADMIN}), mfa_verified_at=now,
        mfa_method=MfaMethod.TOTP, session_id=sess2,
    )

    challenge_svc = ActionChallengeService(
        sessions, _InlineSecretProvider(), clock=lambda: clock_now[0]
    )
    approval_svc = ApprovalService(
        sessions, action_challenge_service=challenge_svc, clock=lambda: clock_now[0]
    )
    ops_svc = BotOperationsService(
        sessions, clock=lambda: clock_now[0], approval_service=approval_svc
    )
    owner_ops = ops_svc.for_principal(owner1)

    # 1. Fast path: pause bot & kill workspace không cần approval
    paused = await owner_ops.pause_bot(bot_id, "Pause kiểm tra fast path")
    assert paused.entry_state is BotEntryState.PAUSED
    killed = await owner_ops.kill_workspace("Kill workspace fast path")
    assert killed.kill_state is WorkspaceKillState.KILLED

    # 2. Bypass release_workspace không approval_id -> 409 APPROVAL_REQUIRED
    try:
        await owner_ops.release_workspace("Bypass release", killed.revision)
        raise AssertionError("Phải chặn bypass release_workspace")
    except ApprovalError as err:
        assert err.status_code == 409
        assert err.code == "APPROVAL_REQUIRED"

    # 3. Release workspace với checker độc lập Risk Admin + step-up -> thành công & one-time
    rel_target = ApprovalTarget(
        action=ACTION_WORKSPACE_RUNTIME_RELEASE,
        subject_type="workspace",
        subject_id=ws,
        payload={"workspace_id": str(ws), "expected_revision": killed.revision},
        expected_revision=killed.revision,
    )
    req_rel = await approval_svc.create_request(owner1, rel_target, "Release sau kiểm tra")
    ch_rel = await challenge_svc.create_challenge(
        risk_admin,
        action=ACTION_WORKSPACE_RUNTIME_RELEASE,
        payload={
            "approval_id": str(req_rel.id),
            "decision": ApprovalDecision.APPROVE.value,
            "payload_hash": req_rel.payload_hash,
        },
    )
    clock_now[0] += timedelta(seconds=31)
    await approval_svc.decide_request(
        risk_admin,
        req_rel.id,
        ApprovalDecision.APPROVE,
        "Risk Admin duyệt release",
        step_up=StepUpProof(
            challenge_id=ch_rel.challenge_id, code=totp.code_at(totp_secret, clock_now[0])
        ),
    )
    released = await owner_ops.release_workspace(
        "Release hợp lệ", killed.revision, approval_id=req_rel.id
    )
    assert released.kill_state is WorkspaceKillState.ACTIVE

    # Replay approval release -> 409 APPROVAL_ALREADY_CONSUMED
    try:
        await owner_ops.release_workspace(
            "Replay release", released.revision, approval_id=req_rel.id
        )
        raise AssertionError("Phải chặn replay release approval")
    except ApprovalError as err:
        assert err.status_code == 409
        assert err.code == "APPROVAL_ALREADY_CONSUMED"

    # 4. Resume bot với checker độc lập Risk Admin
    res_target = ApprovalTarget(
        action=ACTION_BOT_RUNTIME_RESUME,
        subject_type="bot_instance",
        subject_id=bot_id,
        payload={"bot_id": str(bot_id), "expected_revision": paused.revision},
        expected_revision=paused.revision,
    )
    req_res = await approval_svc.create_request(owner1, res_target, "Resume bot")
    ch_res = await challenge_svc.create_challenge(
        risk_admin,
        action=ACTION_BOT_RUNTIME_RESUME,
        payload={
            "approval_id": str(req_res.id),
            "decision": ApprovalDecision.APPROVE.value,
            "payload_hash": req_res.payload_hash,
        },
    )
    clock_now[0] += timedelta(seconds=31)
    await approval_svc.decide_request(
        risk_admin,
        req_res.id,
        ApprovalDecision.APPROVE,
        "Risk Admin duyệt resume",
        step_up=StepUpProof(
            challenge_id=ch_res.challenge_id, code=totp.code_at(totp_secret, clock_now[0])
        ),
    )
    resumed = await owner_ops.resume_bot(
        bot_id, "Resume hợp lệ", paused.revision, approval_id=req_res.id
    )
    assert resumed.entry_state is BotEntryState.ENABLED

    # 5. FlattenAllService: fake snapshot provider (0 network Binance) + snapshot drift + confirm
    snap_ok = FlattenSnapshot(workspace_id=ws, as_of=clock_now[0], bots=())
    snap_drift = FlattenSnapshot(
        workspace_id=ws,
        as_of=clock_now[0],
        bots=(
            FlattenBotSnapshot(
                bot_id=bot_id,
                account_id=account_id,
                bot_control_revision=resumed.revision,
                workspace_control_revision=released.revision,
                targets=(),
            ),
        ),
    )
    active_snap = [snap_ok]

    class _FakeSnapProvider:
        async def capture(self, _uow):
            return active_snap[0]

    flatten_svc = FlattenAllService(
        sessions,
        snapshot_provider=_FakeSnapProvider(),
        operations_factory=ops_svc.for_principal,
        clock=lambda: clock_now[0],
        approval_service=approval_svc,
    ).for_principal(owner1)

    p1 = await flatten_svc.create_preview("Flatten test")
    try:
        await flatten_svc.confirm(
            preview_id=p1.preview_id,
            preview_hash=p1.preview_hash,
            idempotency_key="fl-bypass",
            reason="Bypass flatten",
        )
        raise AssertionError("Phải chặn bypass flatten")
    except ApprovalError as err:
        assert err.status_code == 409
        assert err.code == "APPROVAL_REQUIRED"

    idem_key = f"fl-{uuid4().hex[:8]}"
    fl_target = ApprovalTarget(
        action=ACTION_WORKSPACE_FLATTEN_CONFIRM,
        subject_type="flatten_preview",
        subject_id=p1.preview_id,
        payload={
            "preview_id": str(p1.preview_id),
            "preview_hash": p1.preview_hash,
            "snapshot_hash": p1.snapshot_hash,
            "idempotency_key": idem_key,
        },
    )
    req_fl = await approval_svc.create_request(owner1, fl_target, "Duyệt flatten")
    ch_fl = await challenge_svc.create_challenge(
        risk_admin,
        action=ACTION_WORKSPACE_FLATTEN_CONFIRM,
        payload={
            "approval_id": str(req_fl.id),
            "decision": ApprovalDecision.APPROVE.value,
            "payload_hash": req_fl.payload_hash,
        },
    )
    clock_now[0] += timedelta(seconds=31)
    await approval_svc.decide_request(
        risk_admin,
        req_fl.id,
        ApprovalDecision.APPROVE,
        "Risk Admin duyệt flatten",
        step_up=StepUpProof(
            challenge_id=ch_fl.challenge_id, code=totp.code_at(totp_secret, clock_now[0])
        ),
    )

    # Snapshot drift -> FLATTEN_PREVIEW_STALE, không consume approval
    active_snap[0] = snap_drift
    try:
        await flatten_svc.confirm(
            preview_id=p1.preview_id,
            preview_hash=p1.preview_hash,
            idempotency_key=idem_key,
            reason="Drift flatten",
            approval_id=req_fl.id,
        )
        raise AssertionError("Phải chặn snapshot drift")
    except FlattenAllError as err:
        assert err.reason_code == "FLATTEN_PREVIEW_STALE"

    # Khớp snapshot -> tạo preview mới & approval khớp -> confirm thành công
    p2 = await flatten_svc.create_preview("Flatten khớp")
    idem_ok = f"fl-ok-{uuid4().hex[:8]}"
    fl_target_ok = ApprovalTarget(
        action=ACTION_WORKSPACE_FLATTEN_CONFIRM,
        subject_type="flatten_preview",
        subject_id=p2.preview_id,
        payload={
            "preview_id": str(p2.preview_id),
            "preview_hash": p2.preview_hash,
            "snapshot_hash": p2.snapshot_hash,
            "idempotency_key": idem_ok,
        },
    )
    req_fl_ok = await approval_svc.create_request(owner1, fl_target_ok, "Duyệt flatten khớp")
    ch_fl_ok = await challenge_svc.create_challenge(
        risk_admin,
        action=ACTION_WORKSPACE_FLATTEN_CONFIRM,
        payload={
            "approval_id": str(req_fl_ok.id),
            "decision": ApprovalDecision.APPROVE.value,
            "payload_hash": req_fl_ok.payload_hash,
        },
    )
    clock_now[0] += timedelta(seconds=31)
    await approval_svc.decide_request(
        risk_admin,
        req_fl_ok.id,
        ApprovalDecision.APPROVE,
        "Risk Admin duyệt flatten khớp",
        step_up=StepUpProof(
            challenge_id=ch_fl_ok.challenge_id, code=totp.code_at(totp_secret, clock_now[0])
        ),
    )
    confirmed = await flatten_svc.confirm(
        preview_id=p2.preview_id,
        preview_hash=p2.preview_hash,
        idempotency_key=idem_ok,
        reason="Flatten khớp",
        approval_id=req_fl_ok.id,
    )
    assert confirmed.created is True
    async with UnitOfWork(sessions, workspace_id=ws, actor_membership_id=m1) as unit:
        status_val = (
            await unit.session.execute(
                text("SELECT status FROM approval_request WHERE id = :id"),
                {"id": req_fl_ok.id},
            )
        ).scalar_one()
    assert status_val == ApprovalStatus.CONSUMED.value

    await engine.dispose()
    print("SEC21_RUNTIME_E2E_OK")

asyncio.run(main())
"""

    try:
        subprocess.run(
            [*base_cmd, "up", "-d", "--wait", "postgres", "db-provisioner"],
            cwd=repo_root,
            env=env,
            check=True,
        )
        subprocess.run(
            [*base_cmd, "run", "--rm", "--no-deps", "migrator", "alembic", "upgrade", "head"],
            cwd=repo_root,
            env=env,
            check=True,
        )
        subprocess.run(
            [*base_cmd, "run", "--rm", "--no-deps", "migrator", "alembic", "check"],
            cwd=repo_root,
            env=env,
            check=True,
        )
        heads_out = subprocess.run(
            [*base_cmd, "run", "--rm", "--no-deps", "migrator", "alembic", "heads"],
            cwd=repo_root,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        assert heads_out.stdout.strip().count("(head)") == 1, heads_out.stdout

        seed_out = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                *database_admin_seed_options(repo_root),
                "migrator",
                "/app/.venv/bin/python",
                "-c",
                seed_script,
            ],
            cwd=repo_root,
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert seed_out.returncode == 0, (
            f"SEED_STDOUT:\n{seed_out.stdout}\nSEED_STDERR:\n{seed_out.stderr}"
        )
        seed_line = next(
            line for line in seed_out.stdout.splitlines() if line.startswith("SEED_JSON:")
        )
        seed_payload = seed_line.split("SEED_JSON:", 1)[1].strip()

        out = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "-e",
                f"SEC21_SEED={seed_payload}",
                "admin-web",
                "/app/.venv/bin/python",
                "-c",
                e2e_script,
            ],
            cwd=repo_root,
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert out.returncode == 0, f"STDOUT:\n{out.stdout}\nSTDERR:\n{out.stderr}"
        assert "SEC21_RUNTIME_E2E_OK" in out.stdout
    finally:
        subprocess.run(
            [*base_cmd, "down", "-v", "--remove-orphans"],
            cwd=repo_root,
            env=env,
            check=False,
        )
