"""PostgreSQL Compose E2E cho SEC-21/Task4 (CRY-473): settings & risk appetite approval."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from scripts.docker_image import build_image_reference

from tests.e2e.compose_test_seed import database_admin_seed_options


def test_sec21_settings_approval_e2e() -> None:
    """Compose Postgres E2E: DRAFT→request→checker→publish, bypass/self/revoke/tamper fail."""
    repo_root = Path(__file__).resolve().parents[2]
    compose_file = repo_root / "compose.yaml"
    project_name = f"crypidian-sec21-s4-{uuid4().hex[:10]}"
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
    profile_id = uuid4()
    totp_secret = TotpManager().generate_secret()
    now = datetime.now(UTC)

    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO workspace (id, slug, name, mode, status) "
                "VALUES (:id, :slug, 'SEC21 Settings WS', 'PAPER', 'ACTIVE')"
            ),
            {"id": ws, "slug": f"sec21-s4-{ws.hex[:6]}"},
        )
        await conn.execute(
            text(
                "INSERT INTO user_account (id, email_normalized, password_hash, status) "
                "VALUES (:u1, 'maker@s4.local', 'x', 'ACTIVE'), "
                "(:u2, 'checker@s4.local', 'x', 'ACTIVE')"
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
                "VALUES (:r1, :ws, :m1, 'owner'), (:r2, :ws, :m2, 'owner')"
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
        await conn.execute(
            text(
                "INSERT INTO risk_profile_version "
                "(id, workspace_id, name, version, max_risk_fraction, "
                "max_open_risk_fraction, settings, is_active) "
                "VALUES (:pid, :ws, 'default', 1, 0.01, 0.05, CAST(:cfg AS jsonb), true)"
            ),
            {
                "pid": profile_id,
                "ws": ws,
                "cfg": (
                    '{"schema_version": 1, "hard_caps": {"max_positions": 3, "max_leverage": "5", '
                    '"max_notional": "1000", "max_symbol_notional": "500", '
                    '"max_aggregate_open_risk": "100", "max_concentration_fraction": "0.5", '
                    '"max_daily_loss": "500", "max_rolling_loss": "500", '
                    '"max_account_age_seconds": 60, "max_data_age_seconds": 60}}'
                ),
            },
        )
    await engine.dispose()
    print("SEED_JSON:" + json.dumps({
        "ws": str(ws), "u1": str(u1), "u2": str(u2), "m1": str(m1), "m2": str(m2),
        "sess2": str(sess2), "profile_id": str(profile_id), "totp_secret": totp_secret,
    }))

asyncio.run(main())
"""

    e2e_script = """
import asyncio, json, os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4
from sqlalchemy.ext.asyncio import async_sessionmaker

from trading_bot.adapters.database.engine import create_database_engine, database_url_from_secret
from trading_bot.adapters.database.repositories.approval_requests import ApprovalRequestRepository
from trading_bot.admin.approval_service import ApprovalService
from trading_bot.admin.settings_service import SettingsAdminError, SettingsAdminService
from trading_bot.application.outbox import UnitOfWork
from trading_bot.auth.action_challenge import ActionChallengeService, StepUpProof
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.security import TotpManager
from trading_bot.config.workspace_settings import WorkspaceSettings
from trading_bot.domain.approvals import ApprovalDecision, ApprovalStatus


class _InlineSecretProvider:
    def resolve_mfa_secret(self, workspace_id, reference):
        return reference


def _ws_settings(profile_id: UUID, workspace_risk: str) -> WorkspaceSettings:
    return WorkspaceSettings.model_validate(
        {
            "schema_version": 1,
            "runtime": {"mode": "PAPER", "timezone": "UTC"},
            "market_data": {
                "venue": "BINANCE_USDM",
                "symbols": ["BTCUSDT"],
                "timeframes": ["5m", "1h"],
                "max_age_seconds": 30,
            },
            "features": {"formula_version": "features-v1", "sessions_timezone": "UTC"},
            "strategy": {
                "default_release": "h01-v1",
                "parameters": {},
                "entry_timeframe": "5m",
                "confirmation_timeframe": "1h",
            },
            "risk": {
                "profile_version_id": str(profile_id),
                "workspace_max_open_risk_fraction": workspace_risk,
                "max_drawdown_fraction": "0.10",
            },
            "paper_execution": {
                "quote_asset": "USDT",
                "starting_equity": "10000",
                "fee_schedule_version": "fees-v1",
                "fill_model": "next_bar_with_adverse_costs",
            },
        }
    )


async def main():
    seed = json.loads(os.environ["SEC21_SEED"])
    ws = UUID(seed["ws"])
    u1, u2 = UUID(seed["u1"]), UUID(seed["u2"])
    m1, m2 = UUID(seed["m1"]), UUID(seed["m2"])
    sess2 = UUID(seed["sess2"])
    profile_id = UUID(seed["profile_id"])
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

    checker = Principal(
        user_id=u2,
        membership_id=m2,
        workspace_id=ws,
        roles=frozenset({Role.OWNER}),
        mfa_verified_at=now,
        mfa_method=MfaMethod.TOTP,
        session_id=sess2,
    )
    owner_maker = Principal(
        user_id=u1,
        membership_id=m1,
        workspace_id=ws,
        roles=frozenset({Role.OWNER}),
        mfa_verified_at=now,
        mfa_method=MfaMethod.TOTP,
        session_id=uuid4(),
    )

    clock_now = [now]
    challenge_svc = ActionChallengeService(
        sessions, _InlineSecretProvider(), clock=lambda: clock_now[0]
    )
    approval_svc = ApprovalService(
        sessions, clock=lambda: clock_now[0], action_challenge_service=challenge_svc
    )
    settings_svc = SettingsAdminService(
        sessions,
        action_challenge_service=challenge_svc,
        require_action_step_up=False,
        approval_service=approval_svc,
    )

    # Bootstrap v1 (chưa có bản PUBLISHED nào)
    v1_draft = await settings_svc.create_draft(
        owner_maker,
        settings=_ws_settings(profile_id, "0.04"),
        expected_parent_version_id=None,
    )
    v1_pub = await settings_svc.publish_draft(
        owner_maker, draft_id=UUID(v1_draft["id"]), expected_revision=int(v1_draft["revision"])
    )
    assert v1_pub["status"] == "PUBLISHED"

    # 1. Tạo draft tăng risk (0.04 -> 0.08): direct DRAFT bypass bị chặn 409 APPROVAL_REQUIRED
    v2_draft = await settings_svc.create_draft(
        owner_maker,
        settings=_ws_settings(profile_id, "0.08"),
        expected_parent_version_id=UUID(v1_pub["id"]),
    )
    bypass_caught = False
    try:
        await settings_svc.publish_draft(
            owner_maker, draft_id=UUID(v2_draft["id"]), expected_revision=int(v2_draft["revision"])
        )
    except SettingsAdminError as err:
        bypass_caught = err.status_code == 409 and err.code == "APPROVAL_REQUIRED"
    assert bypass_caught, "Expected DRAFT bypass 409 APPROVAL_REQUIRED"

    # 2. Propose -> self-approval bị chặn 403 -> checker độc lập approve -> publish atomic
    proposed = await settings_svc.propose_draft(
        owner_maker,
        draft_id=UUID(v2_draft["id"]),
        expected_revision=int(v2_draft["revision"]),
        reason="Nâng workspace risk lên 8%",
    )
    req_id = UUID(proposed["approval_request"]["id"])
    req_hash = proposed["approval_request"]["payload_hash"]

    self_caught = False
    try:
        await approval_svc.decide_request(
            owner_maker, req_id, ApprovalDecision.APPROVE, "Tự duyệt", challenge_id=uuid4()
        )
    except Exception as err:
        self_caught = getattr(err, "status_code", None) == 403
    assert self_caught, "Expected self-approval 403"

    ch1 = await challenge_svc.create_challenge(
        checker,
        action="settings.publish",
        payload={
            "approval_id": str(req_id),
            "decision": ApprovalDecision.APPROVE.value,
            "payload_hash": req_hash,
        },
    )
    code1 = totp.code_at(totp_secret, clock_now[0])
    await approval_svc.decide_request(
        checker,
        req_id,
        ApprovalDecision.APPROVE,
        "Checker đã kiểm tra",
        step_up=StepUpProof(challenge_id=ch1.challenge_id, code=code1),
    )

    v2_pub = await settings_svc.publish_draft(
        owner_maker,
        draft_id=UUID(v2_draft["id"]),
        expected_revision=int(v2_draft["revision"]),
        approval_id=req_id,
    )
    assert v2_pub["status"] == "PUBLISHED"
    assert v2_pub["approved_by"] == str(checker.membership_id)

    async with UnitOfWork(sessions, workspace_id=ws, actor_membership_id=m1) as unit:
        repo = ApprovalRequestRepository(unit)
        ledger = await repo.get_by_id(workspace_id=ws, approval_id=req_id)
        assert ledger is not None and ledger.status == ApprovalStatus.CONSUMED.value

    # 3. Cap reduction fast path (0.08 -> 0.03) không cần approval_id
    v3_draft = await settings_svc.create_draft(
        owner_maker,
        settings=_ws_settings(profile_id, "0.03"),
        expected_parent_version_id=UUID(v2_pub["id"]),
    )
    v3_pub = await settings_svc.publish_draft(
        owner_maker, draft_id=UUID(v3_draft["id"]), expected_revision=int(v3_draft["revision"])
    )
    assert v3_pub["status"] == "PUBLISHED"

    # 4. Rollback từ 0.03 về 0.08 (tăng risk) -> bị chặn 409 APPROVAL_REQUIRED
    rb_caught = False
    try:
        await settings_svc.rollback(
            owner_maker, version=int(v2_pub["version"]), reason="Rollback tăng risk"
        )
    except SettingsAdminError as err:
        rb_caught = err.status_code == 409 and err.code == "APPROVAL_REQUIRED"
    assert rb_caught, "Expected rollback increase 409 APPROVAL_REQUIRED"

    # 5. Tamper revision sau khi approve -> 409 APPROVAL_STALE
    clock_now[0] = clock_now[0] + timedelta(seconds=35)
    v4_draft = await settings_svc.create_draft(
        owner_maker,
        settings=_ws_settings(profile_id, "0.09"),
        expected_parent_version_id=UUID(v3_pub["id"]),
    )
    prop4 = await settings_svc.propose_draft(
        owner_maker,
        draft_id=UUID(v4_draft["id"]),
        expected_revision=int(v4_draft["revision"]),
        reason="Test tamper",
    )
    req4_id = UUID(prop4["approval_request"]["id"])
    ch4 = await challenge_svc.create_challenge(
        checker,
        action="settings.publish",
        payload={
            "approval_id": str(req4_id),
            "decision": ApprovalDecision.APPROVE.value,
            "payload_hash": prop4["approval_request"]["payload_hash"],
        },
    )
    code4 = totp.code_at(totp_secret, clock_now[0])
    await approval_svc.decide_request(
        checker,
        req4_id,
        ApprovalDecision.APPROVE,
        "OK",
        step_up=StepUpProof(challenge_id=ch4.challenge_id, code=code4),
    )
    # Sửa draft làm tăng revision -> lệch với approval đã duyệt
    v4_updated = await settings_svc.update_draft(
        owner_maker,
        draft_id=UUID(v4_draft["id"]),
        expected_revision=int(v4_draft["revision"]),
        settings=_ws_settings(profile_id, "0.12"),
    )
    tamper_caught = False
    try:
        await settings_svc.publish_draft(
            owner_maker,
            draft_id=UUID(v4_draft["id"]),
            expected_revision=int(v4_updated["revision"]),
            approval_id=req4_id,
        )
    except SettingsAdminError as err:
        tamper_caught = err.status_code == 409 and err.code == "APPROVAL_STALE"
    assert tamper_caught, "Expected 409 APPROVAL_STALE on tampered draft"

    await engine.dispose()
    print("SEC21_SETTINGS_E2E_OK")

asyncio.run(main())
"""

    try:
        subprocess.run([*base_cmd, "up", "-d", "postgres"], cwd=repo_root, env=env, check=True)
        subprocess.run([*base_cmd, "run", "--rm", "migrator"], cwd=repo_root, env=env, check=True)
        heads_out = subprocess.run(
            [*base_cmd, "run", "--rm", "--no-deps", "migrator", "/app/.venv/bin/alembic", "heads"],
            cwd=repo_root,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        assert "o1b2c3d4e5f6 (head)" in heads_out.stdout
        subprocess.run(
            [*base_cmd, "run", "--rm", "--no-deps", "migrator", "/app/.venv/bin/alembic", "check"],
            cwd=repo_root,
            env=env,
            check=True,
        )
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
            check=True,
            capture_output=True,
            text=True,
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
        assert "SEC21_SETTINGS_E2E_OK" in out.stdout
    finally:
        subprocess.run(
            [*base_cmd, "down", "-v", "--remove-orphans"],
            cwd=repo_root,
            env=env,
            check=False,
        )
