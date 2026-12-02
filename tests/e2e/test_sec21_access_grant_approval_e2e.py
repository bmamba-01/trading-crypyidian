"""Compose Postgres E2E cho SEC-21/Task6 (CRY-475): role/member và BotGrant approval."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from scripts.docker_image import build_image_reference

from tests.e2e.compose_test_seed import database_admin_seed_options


def test_sec21_access_grant_approval_e2e() -> None:
    """Compose Postgres E2E: BotGrant/role maker-checker, revoke checker, scope mismatch."""
    repo_root = Path(__file__).resolve().parents[2]
    compose_file = repo_root / "compose.yaml"
    project_name = f"crypidian-sec21-s6-{uuid4().hex[:10]}"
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
    sess2 = uuid4()
    account_id, account_other = uuid4(), uuid4()
    totp_secret = TotpManager().generate_secret()
    now = datetime.now(UTC)

    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO workspace (id, slug, name, mode, status) "
                "VALUES (:w1, :s1, 'SEC21 Grants WS1', 'PAPER', 'ACTIVE'), "
                "(:w2, :s2, 'SEC21 Grants WS2', 'PAPER', 'ACTIVE')"
            ),
            {
                "w1": ws, "s1": f"sec21-g1-{ws.hex[:6]}",
                "w2": ws_other, "s2": f"sec21-g2-{ws_other.hex[:6]}",
            },
        )
        await conn.execute(
            text(
                "INSERT INTO user_account (id, email_normalized, password_hash, status) "
                "VALUES (:u1, 'o1@g6.local', 'x', 'ACTIVE'), "
                "(:u2, 'o2@g6.local', 'x', 'ACTIVE'), "
                "(:u3, 'op@g6.local', 'x', 'ACTIVE')"
            ),
            {"u1": u1, "u2": u2, "u3": u3},
        )
        await conn.execute(
            text(
                "INSERT INTO user_membership (id, workspace_id, user_id, status) "
                "VALUES (:m1, :ws, :u1, 'ACTIVE'), "
                "(:m2, :ws, :u2, 'ACTIVE'), "
                "(:m3, :ws, :u3, 'ACTIVE'), "
                "(:m_other, :ws_other, :u2, 'ACTIVE')"
            ),
            {
                "m1": m1, "m2": m2, "m3": m3, "m_other": m_other,
                "ws": ws, "ws_other": ws_other, "u1": u1, "u2": u2, "u3": u3,
            },
        )
        await conn.execute(
            text("SELECT set_config('app.workspace_id', :ws, true)"), {"ws": str(ws_other)}
        )
        await conn.execute(
            text(
                "INSERT INTO role_binding (id, workspace_id, membership_id, role) "
                "VALUES (:r_other, :ws_other, :m_other, 'owner')"
            ),
            {"r_other": uuid4(), "ws_other": ws_other, "m_other": m_other},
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
            {
                "r1": uuid4(), "r2": uuid4(), "r3": uuid4(),
                "ws": ws, "m1": m1, "m2": m2, "m3": m3,
            },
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
                "VALUES (:a1, :ws, 'Bot G1', 'binance_usdm', 'PAPER', 'local', 'ENABLED', 500), "
                "(:a2, :ws, 'Bot G2', 'binance_usdm', 'PAPER', 'local', 'ENABLED', 500)"
            ),
            {"a1": account_id, "a2": account_other, "ws": ws},
        )
        q = text(
            "SELECT id FROM bot_instance "
            "WHERE workspace_id = :ws AND trading_account_id = :aid"
        )
        bot_id = (await conn.execute(q, {"ws": ws, "aid": account_id})).scalar_one()
        bot_other = (await conn.execute(q, {"ws": ws, "aid": account_other})).scalar_one()
    await engine.dispose()
    print("SEED_JSON:" + json.dumps({
        "ws": str(ws), "ws_other": str(ws_other),
        "u1": str(u1), "u2": str(u2), "u3": str(u3),
        "m1": str(m1), "m2": str(m2), "m3": str(m3), "m_other": str(m_other),
        "sess2": str(sess2), "account_id": str(account_id),
        "bot_id": str(bot_id), "bot_other": str(bot_other),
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
from trading_bot.admin.bot_grant_service import BotGrantAdminError, BotGrantAdminService
from trading_bot.application.outbox import UnitOfWork
from trading_bot.auth.action_challenge import ActionChallengeService, StepUpProof
from trading_bot.auth.bot_policy import BotPermission
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.security import TotpManager
from trading_bot.domain.approvals import (
    ACTION_BOT_GRANT_WRITE,
    ACTION_MEMBER_ROLE_WRITE,
    ApprovalDecision,
    hash_approval_payload,
)


class _InlineSecretProvider:
    def resolve_mfa_secret(self, workspace_id, reference):
        return reference


async def main():
    seed = json.loads(os.environ["SEC21_SEED"])
    ws = UUID(seed["ws"])
    ws_other = UUID(seed["ws_other"])
    u1, u2 = UUID(seed["u1"]), UUID(seed["u2"])
    m1, m2, m3 = UUID(seed["m1"]), UUID(seed["m2"]), UUID(seed["m3"])
    m_other = UUID(seed["m_other"])
    sess2 = UUID(seed["sess2"])
    account_id = UUID(seed["account_id"])
    bot_id, bot_other = UUID(seed["bot_id"]), UUID(seed["bot_other"])
    totp_secret = seed["totp_secret"]
    totp = TotpManager()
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

    clock_now = [now]
    challenge_svc = ActionChallengeService(
        sessions, _InlineSecretProvider(), clock=lambda: clock_now[0]
    )
    approval_svc = ApprovalService(
        sessions, action_challenge_service=challenge_svc, clock=lambda: clock_now[0]
    )
    grant_svc = BotGrantAdminService(sessions, approval_service=approval_svc)

    # 1. Direct bypass không approval_id -> 409 APPROVAL_REQUIRED
    try:
        await grant_svc.grant(
            owner1, bot_id=bot_id, membership_id=m3,
            permission=BotPermission.RUNTIME_PAUSE, reason="Bypass", now=now,
        )
        raise AssertionError("Phải chặn direct BotGrant bypass")
    except BotGrantAdminError as err:
        assert err.status_code == 409
        assert err.code == "APPROVAL_REQUIRED"

    # 2. Hai Owner khác nhau cấp BotGrant thành công
    expiry = now + timedelta(days=10)
    grant_payload = {
        "bot_id": str(bot_id),
        "membership_id": str(m3),
        "permission": BotPermission.RUNTIME_PAUSE.value,
        "permanent": False,
        "expires_at": expiry.isoformat(),
    }
    grant_target = ApprovalTarget(
        action=ACTION_BOT_GRANT_WRITE,
        subject_type="bot_grant",
        subject_id=bot_id,
        bot_id=bot_id,
        trading_account_id=account_id,
        payload=grant_payload,
    )
    req_grant = await approval_svc.create_request(
        owner1,
        grant_target,
        "Cấp quyền pause cho operator",
    )
    ch1 = await challenge_svc.create_challenge(
        owner2,
        action=ACTION_BOT_GRANT_WRITE,
        payload={
            "approval_id": str(req_grant.id),
            "decision": ApprovalDecision.APPROVE.value,
            "payload_hash": req_grant.payload_hash,
        },
    )
    clock_now[0] += timedelta(seconds=31)
    await approval_svc.decide_request(
        owner2,
        req_grant.id,
        ApprovalDecision.APPROVE,
        "Đồng ý cấp",
        step_up=StepUpProof(
            challenge_id=ch1.challenge_id, code=totp.code_at(totp_secret, clock_now[0])
        ),
    )

    # Scope mismatch (bot_other) bị chặn trước khi mutate và chuyển request sang STALE
    try:
        await grant_svc.grant(
            owner1, bot_id=bot_other, membership_id=m3,
            permission=BotPermission.RUNTIME_PAUSE, reason="Sai bot", expires_at=expiry,
            approval_id=req_grant.id, now=now,
        )
        raise AssertionError("Phải chặn BotGrant scope mismatch")
    except BotGrantAdminError as err:
        assert err.status_code == 409

    # Tạo request mới hợp lệ -> đúng scope -> cấp thành công
    req_grant_ok = await approval_svc.create_request(
        owner1,
        grant_target,
        "Cấp quyền pause cho operator (hợp lệ)",
    )
    ch1_ok = await challenge_svc.create_challenge(
        owner2,
        action=ACTION_BOT_GRANT_WRITE,
        payload={
            "approval_id": str(req_grant_ok.id),
            "decision": ApprovalDecision.APPROVE.value,
            "payload_hash": req_grant_ok.payload_hash,
        },
    )
    clock_now[0] += timedelta(seconds=31)
    await approval_svc.decide_request(
        owner2,
        req_grant_ok.id,
        ApprovalDecision.APPROVE,
        "Đồng ý cấp",
        step_up=StepUpProof(
            challenge_id=ch1_ok.challenge_id, code=totp.code_at(totp_secret, clock_now[0])
        ),
    )
    granted = await grant_svc.grant(
        owner1, bot_id=bot_id, membership_id=m3,
        permission=BotPermission.RUNTIME_PAUSE, reason="Cấp quyền pause cho operator",
        expires_at=expiry, approval_id=req_grant_ok.id, now=now,
    )
    assert granted["permission"] == BotPermission.RUNTIME_PAUSE.value

    # Cross-workspace bị chặn
    try:
        async with UnitOfWork(sessions, workspace_id=ws_other, actor_membership_id=m_other) as unit:
            await approval_svc.consume_request(
                unit.session, other_ws_owner, req_grant_ok.id,
                expected_action=ACTION_BOT_GRANT_WRITE,
                expected_target=grant_target,
                expected_revision=None,
            )
        raise AssertionError("Phải chặn cross-workspace")
    except ApprovalError as err:
        assert err.status_code == 404

    # 3. Thu hồi quyền checker (owner2 -> analyst_reviewer) trước consume -> không mutate
    role_payload = {"membership_id": str(m3), "role": Role.RISK_ADMIN.value}
    role_target = ApprovalTarget(
        action=ACTION_MEMBER_ROLE_WRITE,
        subject_type="user_membership",
        subject_id=m3,
        payload=role_payload,
    )
    req_role = await approval_svc.create_request(
        owner1,
        role_target,
        "Nâng role lên risk_admin",
    )
    ch2 = await challenge_svc.create_challenge(
        owner2,
        action=ACTION_MEMBER_ROLE_WRITE,
        payload={
            "approval_id": str(req_role.id),
            "decision": ApprovalDecision.APPROVE.value,
            "payload_hash": req_role.payload_hash,
        },
    )
    clock_now[0] += timedelta(seconds=31)
    await approval_svc.decide_request(
        owner2,
        req_role.id,
        ApprovalDecision.APPROVE,
        "Duyệt nâng role",
        step_up=StepUpProof(
            challenge_id=ch2.challenge_id, code=totp.code_at(totp_secret, clock_now[0])
        ),
    )
    await engine.dispose()
    print("REQ_ROLE_ID:" + str(req_role.id))

asyncio.run(main())
"""

    downgrade_script = """
import asyncio, json, os
from pathlib import Path
from uuid import UUID, uuid4
from sqlalchemy import text
from trading_bot.adapters.database.engine import create_database_engine, database_url_from_secret

async def main():
    seed = json.loads(os.environ["SEC21_SEED"])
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

    e2e_part2_script = """
import asyncio, json, os
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4
from sqlalchemy.ext.asyncio import async_sessionmaker
from trading_bot.adapters.database.engine import create_database_engine, database_url_from_secret
from trading_bot.admin.approval_service import ApprovalError, ApprovalService, ApprovalTarget
from trading_bot.admin.bot_grant_service import BotGrantAdminService
from trading_bot.application.outbox import UnitOfWork
from trading_bot.auth.action_challenge import ActionChallengeService
from trading_bot.auth.bot_policy import BotPermission
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.domain.approvals import ACTION_MEMBER_ROLE_WRITE

class _InlineSecretProvider:
    def resolve_mfa_secret(self, workspace_id, reference):
        return reference

async def main():
    seed = json.loads(os.environ["SEC21_SEED"])
    req_role_id = UUID(os.environ["REQ_ROLE_ID"])
    ws = UUID(seed["ws"])
    u1 = UUID(seed["u1"])
    m1, m3 = UUID(seed["m1"]), UUID(seed["m3"])
    bot_id = UUID(seed["bot_id"])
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
    challenge_svc = ActionChallengeService(sessions, _InlineSecretProvider())
    approval_svc = ApprovalService(sessions, action_challenge_service=challenge_svc)
    grant_svc = BotGrantAdminService(sessions, approval_service=approval_svc)

    role_payload = {"membership_id": str(m3), "role": Role.RISK_ADMIN.value}
    role_target = ApprovalTarget(
        action=ACTION_MEMBER_ROLE_WRITE,
        subject_type="user_membership",
        subject_id=m3,
        payload=role_payload,
    )

    try:
        async with UnitOfWork(sessions, workspace_id=ws, actor_membership_id=m1) as unit:
            await approval_svc.consume_request(
                unit.session, owner1, req_role_id,
                expected_action=ACTION_MEMBER_ROLE_WRITE,
                expected_target=role_target,
                expected_revision=None,
            )
        raise AssertionError("Phải chặn consume khi checker đã bị thu hồi quyền")
    except ApprovalError as err:
        assert err.status_code == 403
        assert err.code == "APPROVAL_CHECKER_REVOKED"

    # Revoke BotGrant áp dụng ngay không cần approval
    rev = await grant_svc.revoke(
        owner1, bot_id=bot_id, membership_id=m3,
        permission=BotPermission.RUNTIME_PAUSE, reason="Thu hồi cuối ca", now=now,
    )
    assert rev["revoked"] is True

    await engine.dispose()
    print("SEC21_GRANTS_E2E_OK")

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
        req_role_line = next(
            line for line in out.stdout.splitlines() if line.startswith("REQ_ROLE_ID:")
        )
        req_role_id = req_role_line.split("REQ_ROLE_ID:", 1)[1].strip()

        down_out = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                *database_admin_seed_options(repo_root),
                "-e",
                f"SEC21_SEED={seed_payload}",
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
        assert down_out.returncode == 0, f"DOWN_STDOUT:\n{down_out.stdout}\n{down_out.stderr}"

        out2 = subprocess.run(
            [
                *base_cmd,
                "run",
                "--rm",
                "--no-deps",
                "-e",
                f"SEC21_SEED={seed_payload}",
                "-e",
                f"REQ_ROLE_ID={req_role_id}",
                "admin-web",
                "/app/.venv/bin/python",
                "-c",
                e2e_part2_script,
            ],
            cwd=repo_root,
            env=env,
            check=False,
            capture_output=True,
            text=True,
        )
        assert out2.returncode == 0, f"STDOUT2:\n{out2.stdout}\nSTDERR2:\n{out2.stderr}"
        assert "SEC21_GRANTS_E2E_OK" in out2.stdout
    finally:
        subprocess.run(
            [*base_cmd, "down", "-v", "--remove-orphans"],
            cwd=repo_root,
            env=env,
            check=False,
        )
