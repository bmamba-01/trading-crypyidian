"""Compose PostgreSQL E2E cho CRY-460: maker-checker cho mọi Live-affecting actions."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from scripts.docker_image import build_image_reference

from tests.e2e.compose_test_seed import database_admin_seed_options


def test_live_action_maker_checker_e2e() -> None:
    """E2E Postgres: self-approval, 2 membership, tamper, expiry, replay, revoke, concurrent."""
    repo_root = Path(__file__).resolve().parents[2]
    compose_file = repo_root / "compose.yaml"
    project_name = f"crypidian-cry460-{uuid4().hex[:10]}"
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
    ws, ws_other = uuid4(), uuid4()
    u1, u2, u3 = uuid4(), uuid4(), uuid4()
    m1, m2, m3, m_other = uuid4(), uuid4(), uuid4(), uuid4()
    sess1, sess2 = uuid4(), uuid4()
    account_id = uuid4()
    totp1 = TotpManager().generate_secret()
    totp2 = TotpManager().generate_secret()
    now = datetime.now(UTC)

    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO workspace (id, slug, name, mode, status) "
                "VALUES (:w1, :s1, 'CRY460 WS1', 'PAPER', 'ACTIVE'), "
                "(:w2, :s2, 'CRY460 WS2', 'PAPER', 'ACTIVE')"
            ),
            {
                "w1": ws, "s1": f"cry460-1-{ws.hex[:6]}",
                "w2": ws_other, "s2": f"cry460-2-{ws_other.hex[:6]}",
            },
        )
        await conn.execute(
            text(
                "INSERT INTO user_account (id, email_normalized, password_hash, status) "
                "VALUES (:u1, 'o1@460.local', 'x', 'ACTIVE'), "
                "(:u2, 'o2@460.local', 'x', 'ACTIVE'), "
                "(:u3, 'op@460.local', 'x', 'ACTIVE')"
            ),
            {"u1": u1, "u2": u2, "u3": u3},
        )
        await conn.execute(
            text(
                "INSERT INTO user_membership (id, workspace_id, user_id, status) "
                "VALUES (:m1, :ws, :u1, 'ACTIVE'), (:m2, :ws, :u2, 'ACTIVE'), "
                "(:m3, :ws, :u3, 'ACTIVE'), (:mo, :wso, :u2, 'ACTIVE')"
            ),
            {
                "m1": m1, "m2": m2, "m3": m3, "mo": m_other,
                "ws": ws, "wso": ws_other, "u1": u1, "u2": u2, "u3": u3,
            },
        )
        await conn.execute(
            text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_other)}
        )
        await conn.execute(
            text(
                "INSERT INTO role_binding (id, workspace_id, membership_id, role) "
                "VALUES (:ro, :wso, :mo, 'owner')"
            ),
            {"ro": uuid4(), "wso": ws_other, "mo": m_other},
        )
        await conn.execute(
            text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws)}
        )
        await conn.execute(
            text(
                "INSERT INTO role_binding (id, workspace_id, membership_id, role) "
                "VALUES (:r1, :ws, :m1, 'owner'), (:r2, :ws, :m2, 'owner'), "
                "(:r3, :ws, :m3, 'operator')"
            ),
            {"r1": uuid4(), "r2": uuid4(), "r3": uuid4(), "ws": ws, "m1": m1, "m2": m2, "m3": m3},
        )
        await conn.execute(
            text(
                "INSERT INTO session "
                "(id, workspace_id, membership_id, token_hash, mfa_verified_at, expires_at) "
                "VALUES (:s1, :ws, :m1, :th1, :now, :exp), (:s2, :ws, :m2, :th2, :now, :exp)"
            ),
            {
                "s1": sess1, "s2": sess2, "ws": ws, "m1": m1, "m2": m2,
                "th1": f"h1-{sess1.hex}", "th2": f"h2-{sess2.hex}",
                "now": now, "exp": now + timedelta(days=5),
            },
        )
        await conn.execute(
            text(
                "INSERT INTO mfa_factor "
                "(id, workspace_id, membership_id, factor_type, secret_reference, verified_at) "
                "VALUES (:f1, :ws, :m1, 'TOTP', :t1, :now), (:f2, :ws, :m2, 'TOTP', :t2, :now)"
            ),
            {"f1": uuid4(), "f2": uuid4(), "ws": ws, "m1": m1, "m2": m2,
             "t1": totp1, "t2": totp2, "now": now},
        )
        await conn.execute(
            text(
                "INSERT INTO trading_account "
                "(id, workspace_id, name, venue, mode, environment, status, max_notional) "
                "VALUES (:a1, :ws, 'Bot 460', 'binance_usdm', 'PAPER', 'local', 'ENABLED', 500)"
            ),
            {"a1": account_id, "ws": ws},
        )
        q = text(
            "SELECT id FROM bot_instance WHERE workspace_id = :ws AND trading_account_id = :aid"
        )
        bot_id = (await conn.execute(q, {"ws": ws, "aid": account_id})).scalar_one()
    await engine.dispose()
    print("SEED_JSON:" + json.dumps({
        "ws": str(ws), "ws_other": str(ws_other),
        "u1": str(u1), "u2": str(u2), "m1": str(m1), "m2": str(m2),
        "m3": str(m3), "m_other": str(m_other), "sess1": str(sess1), "sess2": str(sess2),
        "account_id": str(account_id), "bot_id": str(bot_id),
        "totp1": totp1, "totp2": totp2,
    }))

asyncio.run(main())
"""

    e2e_part1 = """
import asyncio, json, os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from trading_bot.adapters.database.engine import create_database_engine, database_url_from_secret
from trading_bot.admin.approval_service import ApprovalError, ApprovalService, ApprovalTarget
from trading_bot.application.bot_operations import BotOperationsService
from trading_bot.application.outbox import UnitOfWork
from trading_bot.auth.action_challenge import ActionChallengeService, StepUpProof
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.security import TotpManager
from trading_bot.domain.approvals import (
    ACTION_ACCOUNT_CREDENTIAL_BIND,
    ACTION_ENVIRONMENT_LIVE_ENABLE,
    ACTION_MEMBER_INVITATION_CREATE,
    ACTION_MEMBER_MFA_RESET,
    ACTION_WORKSPACE_RUNTIME_RELEASE,
    ApprovalDecision,
    ApprovalStatus,
)


class _InlineSecretProvider:
    def resolve_mfa_secret(self, workspace_id, reference):
        return reference


async def main():
    seed = json.loads(os.environ["CRY460_SEED"])
    ws, ws_other = UUID(seed["ws"]), UUID(seed["ws_other"])
    u1, u2 = UUID(seed["u1"]), UUID(seed["u2"])
    m1, m2, m3, m_other = (
        UUID(seed["m1"]), UUID(seed["m2"]), UUID(seed["m3"]), UUID(seed["m_other"])
    )
    sess1, sess2 = UUID(seed["sess1"]), UUID(seed["sess2"])
    account_id, bot_id = UUID(seed["account_id"]), UUID(seed["bot_id"])
    totp1, totp2 = seed["totp1"], seed["totp2"]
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
        mfa_method=MfaMethod.TOTP, session_id=sess1,
    )
    owner2 = Principal(
        user_id=u2, membership_id=m2, workspace_id=ws,
        roles=frozenset({Role.OWNER}), mfa_verified_at=now,
        mfa_method=MfaMethod.TOTP, session_id=sess2,
    )
    other_ws_owner = Principal(
        user_id=u2, membership_id=m_other, workspace_id=ws_other,
        roles=frozenset({Role.OWNER}), mfa_verified_at=now,
        mfa_method=MfaMethod.TOTP, session_id=uuid4(),
    )

    challenge_svc = ActionChallengeService(
        sessions, _InlineSecretProvider(), clock=lambda: clock_now[0]
    )
    approval_svc = ApprovalService(
        sessions, action_challenge_service=challenge_svc, clock=lambda: clock_now[0]
    )
    ops_svc = BotOperationsService(
        sessions, clock=lambda: clock_now[0], approval_service=approval_svc
    ).for_principal(owner1)

    # 1. Pause/Kill fast-path không cần approval
    paused = await ops_svc.pause_bot(bot_id, "Fast path pause")
    assert paused.entry_state.value == "PAUSED"
    killed = await ops_svc.kill_workspace("Fast path kill")
    assert killed.kill_state.value == "KILLED"

    # 2. Self-approval bị chặn kể cả với Owner
    live_target = ApprovalTarget(
        action=ACTION_ENVIRONMENT_LIVE_ENABLE,
        subject_type="workspace",
        subject_id=ws,
        payload={"workspace_id": str(ws), "environment": "LIVE"},
    )
    req_live = await approval_svc.create_request(owner1, live_target, "Bật Live test")
    ch_self = await challenge_svc.create_challenge(
        owner1,
        action=ACTION_ENVIRONMENT_LIVE_ENABLE,
        payload={
            "approval_id": str(req_live.id),
            "decision": ApprovalDecision.APPROVE.value,
            "payload_hash": req_live.payload_hash,
        },
    )
    clock_now[0] += timedelta(seconds=31)
    try:
        await approval_svc.decide_request(
            owner1,
            req_live.id,
            ApprovalDecision.APPROVE,
            "Self approve",
            step_up=StepUpProof(
                challenge_id=ch_self.challenge_id, code=totp.code_at(totp1, clock_now[0])
            ),
        )
        raise AssertionError("Phải chặn self-approval")
    except ApprovalError as err:
        assert err.status_code == 403
        assert err.code == "APPROVAL_SELF_APPROVAL_FORBIDDEN"

    # 3. Hai membership khác nhau duyệt + payload tamper -> STALE + concurrent consume
    ch_ok = await challenge_svc.create_challenge(
        owner2,
        action=ACTION_ENVIRONMENT_LIVE_ENABLE,
        payload={
            "approval_id": str(req_live.id),
            "decision": ApprovalDecision.APPROVE.value,
            "payload_hash": req_live.payload_hash,
        },
    )
    clock_now[0] += timedelta(seconds=31)
    await approval_svc.decide_request(
        owner2,
        req_live.id,
        ApprovalDecision.APPROVE,
        "Owner2 duyệt",
        step_up=StepUpProof(
            challenge_id=ch_ok.challenge_id, code=totp.code_at(totp2, clock_now[0])
        ),
    )

    # Cross-workspace 404
    try:
        async with UnitOfWork(sessions, workspace_id=ws_other, actor_membership_id=m_other) as u:
            await approval_svc.consume_request(
                u.session, other_ws_owner, req_live.id,
                expected_action=ACTION_ENVIRONMENT_LIVE_ENABLE,
                expected_target=live_target,
                expected_revision=None,
            )
        raise AssertionError("Phải chặn cross-workspace")
    except ApprovalError as err:
        assert err.status_code == 404

    # Payload tamper -> 409 APPROVAL_STALE & lưu bền vững STALE
    tamper_target = ApprovalTarget(
        action=ACTION_ENVIRONMENT_LIVE_ENABLE,
        subject_type="workspace",
        subject_id=ws,
        payload={"workspace_id": str(ws), "environment": "LIVE", "tamper": True},
    )
    try:
        async with UnitOfWork(sessions, workspace_id=ws, actor_membership_id=m1) as u:
            await approval_svc.consume_request(
                u.session, owner1, req_live.id,
                expected_action=ACTION_ENVIRONMENT_LIVE_ENABLE,
                expected_target=tamper_target,
                expected_revision=None,
            )
        raise AssertionError("Phải chặn payload tamper")
    except ApprovalError as err:
        assert err.status_code == 409
        assert err.code == "APPROVAL_STALE"

    # Concurrent consume trên ACTION_ACCOUNT_CREDENTIAL_BIND -> 1 OK, 1 ALREADY_CONSUMED
    bind_target = ApprovalTarget(
        action=ACTION_ACCOUNT_CREDENTIAL_BIND,
        subject_type="trading_account",
        subject_id=account_id,
        payload={"account_id": str(account_id), "secret_ref": "vault://prod/k1"},
    )
    req_bind = await approval_svc.create_request(owner1, bind_target, "Bind account key ref")
    ch_bind = await challenge_svc.create_challenge(
        owner2,
        action=ACTION_ACCOUNT_CREDENTIAL_BIND,
        payload={
            "approval_id": str(req_bind.id),
            "decision": ApprovalDecision.APPROVE.value,
            "payload_hash": req_bind.payload_hash,
        },
    )
    clock_now[0] += timedelta(seconds=31)
    await approval_svc.decide_request(
        owner2,
        req_bind.id,
        ApprovalDecision.APPROVE,
        "Owner2 duyệt bind",
        step_up=StepUpProof(
            challenge_id=ch_bind.challenge_id, code=totp.code_at(totp2, clock_now[0])
        ),
    )

    async def _try_bind():
        try:
            async with UnitOfWork(sessions, workspace_id=ws, actor_membership_id=m1) as u:
                await approval_svc.consume_request(
                    u.session, owner1, req_bind.id,
                    expected_action=ACTION_ACCOUNT_CREDENTIAL_BIND,
                    expected_target=bind_target,
                    expected_revision=None,
                )
            return "OK"
        except ApprovalError as err:
            return err.code

    r1, r2 = await asyncio.gather(_try_bind(), _try_bind())
    assert sorted([r1, r2]) == ["APPROVAL_ALREADY_CONSUMED", "OK"], (r1, r2)

    # 4. Tạo & duyệt MFA reset để kiểm tra checker revocation ở part2
    mfa_target = ApprovalTarget(
        action=ACTION_MEMBER_MFA_RESET,
        subject_type="user_membership",
        subject_id=m3,
        payload={"membership_id": str(m3)},
    )
    req_mfa = await approval_svc.create_request(owner1, mfa_target, "Reset MFA")
    ch_mfa = await challenge_svc.create_challenge(
        owner2,
        action=ACTION_MEMBER_MFA_RESET,
        payload={
            "approval_id": str(req_mfa.id),
            "decision": ApprovalDecision.APPROVE.value,
            "payload_hash": req_mfa.payload_hash,
        },
    )
    clock_now[0] += timedelta(seconds=31)
    await approval_svc.decide_request(
        owner2,
        req_mfa.id,
        ApprovalDecision.APPROVE,
        "Owner2 duyệt MFA reset",
        step_up=StepUpProof(
            challenge_id=ch_mfa.challenge_id, code=totp.code_at(totp2, clock_now[0])
        ),
    )

    # Kiểm tra audit trail đầy đủ
    async with UnitOfWork(sessions, workspace_id=ws, actor_membership_id=m1) as u:
        audit_cnt = (
            await u.session.execute(
                text(
                    "SELECT count(*) FROM audit_event "
                    "WHERE workspace_id = :ws AND action LIKE 'approval.%'"
                ),
                {"ws": ws},
            )
        ).scalar_one()
    assert audit_cnt >= 4, audit_cnt

    # Dọn release workspace cho sạch
    rel_target = ApprovalTarget(
        action=ACTION_WORKSPACE_RUNTIME_RELEASE,
        subject_type="workspace",
        subject_id=ws,
        expected_revision=killed.revision,
        payload={"workspace_id": str(ws), "expected_revision": killed.revision},
    )
    req_rel = await approval_svc.create_request(owner1, rel_target, "Release")
    ch_rel = await challenge_svc.create_challenge(
        owner2,
        action=ACTION_WORKSPACE_RUNTIME_RELEASE,
        payload={
            "approval_id": str(req_rel.id),
            "decision": ApprovalDecision.APPROVE.value,
            "payload_hash": req_rel.payload_hash,
        },
    )
    clock_now[0] += timedelta(seconds=31)
    await approval_svc.decide_request(
        owner2,
        req_rel.id,
        ApprovalDecision.APPROVE,
        "Owner2 duyệt release",
        step_up=StepUpProof(
            challenge_id=ch_rel.challenge_id, code=totp.code_at(totp2, clock_now[0])
        ),
    )
    released = await ops_svc.release_workspace(
        "Release ok", killed.revision, approval_id=req_rel.id
    )
    assert released.kill_state.value == "ACTIVE"

    # 5. Expired approval -> 409 APPROVAL_EXPIRED (đẩy clock 2 ngày sau release)
    inv_target = ApprovalTarget(
        action=ACTION_MEMBER_INVITATION_CREATE,
        subject_type="workspace",
        subject_id=ws,
        payload={"email": "new@460.local", "role": Role.RISK_ADMIN.value},
    )
    req_exp = await approval_svc.create_request(owner1, inv_target, "Mời risk admin")
    ch_exp = await challenge_svc.create_challenge(
        owner2,
        action=ACTION_MEMBER_INVITATION_CREATE,
        payload={
            "approval_id": str(req_exp.id),
            "decision": ApprovalDecision.APPROVE.value,
            "payload_hash": req_exp.payload_hash,
        },
    )
    clock_now[0] += timedelta(seconds=31)
    await approval_svc.decide_request(
        owner2,
        req_exp.id,
        ApprovalDecision.APPROVE,
        "Owner2 duyệt mời",
        step_up=StepUpProof(
            challenge_id=ch_exp.challenge_id, code=totp.code_at(totp2, clock_now[0])
        ),
    )
    clock_now[0] += timedelta(days=2)
    try:
        async with UnitOfWork(sessions, workspace_id=ws, actor_membership_id=m1) as u:
            await approval_svc.consume_request(
                u.session, owner1, req_exp.id,
                expected_action=ACTION_MEMBER_INVITATION_CREATE,
                expected_target=inv_target,
                expected_revision=None,
            )
        raise AssertionError("Phải chặn approval hết hạn")
    except ApprovalError as err:
        assert err.status_code == 409
        assert err.code == "APPROVAL_EXPIRED"

    await engine.dispose()
    print("REQ_MFA_ID:" + str(req_mfa.id))

asyncio.run(main())
"""

    downgrade_script = """
import asyncio, json, os
from pathlib import Path
from uuid import UUID, uuid4
from sqlalchemy import text
from trading_bot.adapters.database.engine import create_database_engine, database_url_from_secret

async def main():
    seed = json.loads(os.environ["CRY460_SEED"])
    ws, m2 = UUID(seed["ws"]), UUID(seed["m2"])
    url = database_url_from_secret(
        username=os.environ["TRADING_BOT_DATABASE_USER"],
        password_file=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]),
        host=os.environ.get("TRADING_BOT_DATABASE_HOST", "postgres"),
        database=os.environ.get("TRADING_BOT_DATABASE_NAME", "crypidian"),
    )
    engine = create_database_engine(url)
    async with engine.begin() as conn:
        await conn.execute(
            text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws)}
        )
        await conn.execute(
            text("DELETE FROM role_binding WHERE workspace_id = :ws AND membership_id = :m2"),
            {"ws": ws, "m2": m2},
        )
        await conn.execute(
            text(
                "INSERT INTO role_binding (id, workspace_id, membership_id, role) "
                "VALUES (:id, :ws, :m2, 'analyst_reviewer')"
            ),
            {"id": uuid4(), "ws": ws, "m2": m2},
        )
    await engine.dispose()

asyncio.run(main())
"""

    e2e_part2 = """
import asyncio, json, os
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4
from sqlalchemy.ext.asyncio import async_sessionmaker
from trading_bot.adapters.database.engine import create_database_engine, database_url_from_secret
from trading_bot.admin.approval_service import ApprovalError, ApprovalService, ApprovalTarget
from trading_bot.application.outbox import UnitOfWork
from trading_bot.auth.action_challenge import ActionChallengeService
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.domain.approvals import ACTION_MEMBER_MFA_RESET

class _InlineSecretProvider:
    def resolve_mfa_secret(self, workspace_id, reference):
        return reference

async def main():
    seed = json.loads(os.environ["CRY460_SEED"])
    req_mfa_id = UUID(os.environ["REQ_MFA_ID"])
    ws, m1, m3, u1 = UUID(seed["ws"]), UUID(seed["m1"]), UUID(seed["m3"]), UUID(seed["u1"])
    now = datetime.now(UTC)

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
    approval_svc = ApprovalService(
        sessions, action_challenge_service=ActionChallengeService(sessions, _InlineSecretProvider())
    )
    mfa_target = ApprovalTarget(
        action=ACTION_MEMBER_MFA_RESET,
        subject_type="user_membership",
        subject_id=m3,
        payload={"membership_id": str(m3)},
    )
    try:
        async with UnitOfWork(sessions, workspace_id=ws, actor_membership_id=m1) as u:
            await approval_svc.consume_request(
                u.session, owner1, req_mfa_id,
                expected_action=ACTION_MEMBER_MFA_RESET,
                expected_target=mfa_target,
                expected_revision=None,
            )
        raise AssertionError("Phải chặn checker bị thu hồi quyền")
    except ApprovalError as err:
        assert err.status_code == 403
        assert err.code == "APPROVAL_CHECKER_REVOKED"

    await engine.dispose()
    print("CRY460_E2E_OK")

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
        assert seed_out.returncode == 0, f"{seed_out.stdout}\n{seed_out.stderr}"
        seed_payload = (
            next(line for line in seed_out.stdout.splitlines() if line.startswith("SEED_JSON:"))
            .split("SEED_JSON:", 1)[1]
            .strip()
        )

        out1 = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "-e",
                f"CRY460_SEED={seed_payload}",
                "admin-web",
                "/app/.venv/bin/python",
                "-c",
                e2e_part1,
            ],
            cwd=repo_root,
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert out1.returncode == 0, f"STDOUT1:\n{out1.stdout}\nSTDERR1:\n{out1.stderr}"
        req_mfa_id = (
            next(line for line in out1.stdout.splitlines() if line.startswith("REQ_MFA_ID:"))
            .split("REQ_MFA_ID:", 1)[1]
            .strip()
        )

        down_out = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                *database_admin_seed_options(repo_root),
                "-e",
                f"CRY460_SEED={seed_payload}",
                "migrator",
                "/app/.venv/bin/python",
                "-c",
                downgrade_script,
            ],
            cwd=repo_root,
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert down_out.returncode == 0, f"{down_out.stdout}\n{down_out.stderr}"

        out2 = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "-e",
                f"CRY460_SEED={seed_payload}",
                "-e",
                f"REQ_MFA_ID={req_mfa_id}",
                "admin-web",
                "/app/.venv/bin/python",
                "-c",
                e2e_part2,
            ],
            cwd=repo_root,
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert out2.returncode == 0, f"STDOUT2:\n{out2.stdout}\nSTDERR2:\n{out2.stderr}"
        assert "CRY460_E2E_OK" in out2.stdout
    finally:
        subprocess.run(
            [*base_cmd, "down", "-v", "--remove-orphans"],
            cwd=repo_root,
            env=env,
            check=False,
        )
