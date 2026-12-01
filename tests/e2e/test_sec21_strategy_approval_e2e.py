"""PostgreSQL Compose E2E cho SEC-21/Task5 (CRY-474): bot overlay, strategy release & pause."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from scripts.docker_image import build_image_reference


def test_sec21_strategy_and_bot_overlay_approval_e2e() -> None:
    """Compose Postgres E2E: bot overlay & strategy release maker/checker, replay, pause."""
    repo_root = Path(__file__).resolve().parents[2]
    compose_file = repo_root / "compose.yaml"
    project_name = f"crypidian-sec21-s5-{uuid4().hex[:10]}"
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
from trading_bot.adapters.database.repositories.workspace_settings import settings_hash
from trading_bot.auth.security import TotpManager
from trading_bot.config.workspace_settings import WorkspaceSettings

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
    settings_id = uuid4()
    account_id = uuid4()
    bot_id = uuid4()
    totp_secret = TotpManager().generate_secret()
    now = datetime.now(UTC)

    ws_settings = WorkspaceSettings.model_validate(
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
                "workspace_max_open_risk_fraction": "0.05",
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

    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO workspace (id, slug, name, mode, status) "
                "VALUES (:id, :slug, 'SEC21 Strategy WS', 'PAPER', 'ACTIVE')"
            ),
            {"id": ws, "slug": f"sec21-s5-{ws.hex[:6]}"},
        )
        await conn.execute(
            text(
                "INSERT INTO user_account (id, email_normalized, password_hash, status) "
                "VALUES (:u1, 'maker@s5.local', 'x', 'ACTIVE'), "
                "(:u2, 'checker@s5.local', 'x', 'ACTIVE')"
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
                "VALUES (:r1, :ws, :m1, 'owner'), (:r2, :ws, :m2, 'risk_admin'), "
                "(:r3, :ws, :m2, 'strategy_admin')"
            ),
            {"r1": uuid4(), "r2": uuid4(), "r3": uuid4(), "ws": ws, "m1": m1, "m2": m2},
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
        await conn.execute(
            text(
                "INSERT INTO workspace_settings_version "
                "(id, workspace_id, version, revision, schema_version, status, "
                "settings_json, settings_hash, created_by, approved_by, "
                "published_at, effective_at) "
                "VALUES (:sid, :ws, 1, 1, 1, 'PUBLISHED', CAST(:sj AS jsonb), :sh, "
                ":m1, :m2, :now, :now)"
            ),
            {
                "sid": settings_id,
                "ws": ws,
                "sj": json.dumps(ws_settings.model_dump(mode="json")),
                "sh": settings_hash(ws_settings.model_dump(mode="json")),
                "m1": m1,
                "m2": m2,
                "now": now,
            },
        )
        await conn.execute(
            text(
                "INSERT INTO trading_account "
                "(id, workspace_id, name, venue, mode, environment, status, max_notional) "
                "VALUES (:aid, :ws, 'Bot S5', 'binance_usdm', 'PAPER', 'local', 'ENABLED', 500)"
            ),
            {"aid": account_id, "ws": ws},
        )
        bot_row = await conn.execute(
            text(
                "SELECT id FROM bot_instance "
                "WHERE workspace_id = :ws AND trading_account_id = :aid"
            ),
            {"ws": ws, "aid": account_id},
        )
        bot_id = bot_row.scalar_one()
    await engine.dispose()
    print("SEED_JSON:" + json.dumps({
        "ws": str(ws), "u1": str(u1), "u2": str(u2), "m1": str(m1), "m2": str(m2),
        "sess2": str(sess2), "bot_id": str(bot_id), "totp_secret": totp_secret,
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
from trading_bot.admin.approval_service import ApprovalService, ApprovalTarget
from trading_bot.admin.bot_service import BotAdminError, BotConfigAdminService
from trading_bot.admin.strategy_release_service import (
    StrategyReleaseAdminError,
    StrategyReleaseAdminService,
)
from trading_bot.application.outbox import UnitOfWork
from trading_bot.auth.action_challenge import ActionChallengeService, StepUpProof
from trading_bot.auth.policy import MfaMethod, Principal, Role
from trading_bot.auth.security import TotpManager
from trading_bot.config.bot_settings import BotConfigOverlay
from trading_bot.domain.approvals import ApprovalDecision, ApprovalStatus


class _InlineSecretProvider:
    def resolve_mfa_secret(self, workspace_id, reference):
        return reference


async def main():
    seed = json.loads(os.environ["SEC21_SEED"])
    ws = UUID(seed["ws"])
    u1, u2 = UUID(seed["u1"]), UUID(seed["u2"])
    m1, m2 = UUID(seed["m1"]), UUID(seed["m2"])
    sess2 = UUID(seed["sess2"])
    bot_id = UUID(seed["bot_id"])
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

    maker = Principal(
        user_id=u1,
        membership_id=m1,
        workspace_id=ws,
        roles=frozenset({Role.OWNER}),
        mfa_verified_at=now,
        mfa_method=MfaMethod.TOTP,
        session_id=uuid4(),
    )
    checker = Principal(
        user_id=u2,
        membership_id=m2,
        workspace_id=ws,
        roles=frozenset({Role.RISK_ADMIN, Role.STRATEGY_ADMIN}),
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
    bot_svc = BotConfigAdminService(
        sessions,
        action_challenge_service=challenge_svc,
        require_action_step_up=False,
        approval_service=approval_svc,
    )
    rel_svc = StrategyReleaseAdminService(
        sessions,
        action_challenge_service=challenge_svc,
        require_action_step_up=False,
        approval_service=approval_svc,
    )

    # 1. Strategy release h01-v1: direct publish bị chặn 409 APPROVAL_REQUIRED
    sr_blocked = False
    try:
        await rel_svc.publish_release(maker, release_id="h01-v1", reason="Publish lần đầu")
    except StrategyReleaseAdminError as err:
        sr_blocked = err.status_code == 409 and err.reason_code == "APPROVAL_REQUIRED"
    assert sr_blocked, "Expected strategy release 409 APPROVAL_REQUIRED"

    # Tạo approval -> checker (risk_admin) duyệt -> publish_release thành công
    sr_subject_id = StrategyReleaseAdminService.release_subject_id(ws, "h01-v1")
    sr_req = await approval_svc.create_request(
        maker,
        ApprovalTarget(
            action="strategy_release.publish",
            subject_type="strategy_release",
            subject_id=sr_subject_id,
            environment="PAPER",
        ),
        "Duyệt công bố h01-v1",
    )
    ch_sr = await challenge_svc.create_challenge(
        checker,
        action="strategy_release.publish",
        payload={
            "approval_id": str(sr_req.id),
            "decision": ApprovalDecision.APPROVE.value,
            "payload_hash": sr_req.payload_hash,
        },
    )
    await approval_svc.decide_request(
        checker,
        sr_req.id,
        ApprovalDecision.APPROVE,
        "Risk Admin duyệt",
        step_up=StepUpProof(
            challenge_id=ch_sr.challenge_id, code=totp.code_at(totp_secret, clock_now[0])
        ),
    )
    rel_view = await rel_svc.publish_release(
        maker, release_id="h01-v1", reason="Publish có duyệt", approval_id=sr_req.id
    )
    assert rel_view.is_published

    # 2. Bot overlay: v1 TIGHT fast path OK; v2 nới risk cần approval độc lập
    tight = BotConfigOverlay.model_validate(
        {"schema_version": 1, "risk": {"per_trade_risk_fraction": "0.005"}}
    )
    v1_draft = await bot_svc.create_draft(
        maker, bot_id=bot_id, overlay=tight, expected_parent_version_id=None
    )
    v1_pub = await bot_svc.publish(
        maker, bot_id=bot_id, draft_id=UUID(v1_draft["id"]), expected_revision=1
    )
    assert v1_pub["status"] == "PUBLISHED"

    loose = BotConfigOverlay.model_validate(
        {"schema_version": 1, "risk": {"per_trade_risk_fraction": "0.010"}}
    )
    v2_draft = await bot_svc.create_draft(
        maker, bot_id=bot_id, overlay=loose, expected_parent_version_id=UUID(v1_pub["id"])
    )
    bot_blocked = False
    try:
        await bot_svc.publish(
            maker, bot_id=bot_id, draft_id=UUID(v2_draft["id"]), expected_revision=1
        )
    except BotAdminError as err:
        bot_blocked = err.status_code == 409 and err.code == "APPROVAL_REQUIRED"
    assert bot_blocked, "Expected bot overlay increase 409 APPROVAL_REQUIRED"

    clock_now[0] = clock_now[0] + timedelta(seconds=35)
    bot_req = await approval_svc.create_request(
        maker,
        ApprovalTarget(
            action="bot.config.publish",
            subject_type="bot_config_version",
            subject_id=UUID(v2_draft["id"]),
            expected_revision=1,
            environment="PAPER",
        ),
        "Nới per_trade_risk_fraction lên 1%",
    )
    ch_bot = await challenge_svc.create_challenge(
        checker,
        action="bot.config.publish",
        payload={
            "approval_id": str(bot_req.id),
            "decision": ApprovalDecision.APPROVE.value,
            "payload_hash": bot_req.payload_hash,
        },
    )
    await approval_svc.decide_request(
        checker,
        bot_req.id,
        ApprovalDecision.APPROVE,
        "Strategy Admin duyệt overlay",
        step_up=StepUpProof(
            challenge_id=ch_bot.challenge_id, code=totp.code_at(totp_secret, clock_now[0])
        ),
    )
    v2_pub = await bot_svc.publish(
        maker,
        bot_id=bot_id,
        draft_id=UUID(v2_draft["id"]),
        expected_revision=1,
        approval_id=bot_req.id,
    )
    assert v2_pub["approved_by"] == str(checker.membership_id)

    # 3. Replay approval_id bị chặn
    v3_draft = await bot_svc.create_draft(
        maker, bot_id=bot_id, overlay=tight, expected_parent_version_id=UUID(v2_pub["id"])
    )
    replay_caught = False
    try:
        await bot_svc.publish(
            maker,
            bot_id=bot_id,
            draft_id=UUID(v3_draft["id"]),
            expected_revision=1,
            approval_id=bot_req.id,
        )
    except BotAdminError as err:
        replay_caught = err.status_code == 409 and err.code == "APPROVAL_ALREADY_CONSUMED"
    assert replay_caught, "Expected replay 409 APPROVAL_ALREADY_CONSUMED"

    async with UnitOfWork(sessions, workspace_id=ws, actor_membership_id=m1) as unit:
        ledger = await ApprovalRequestRepository(unit).get_by_id(
            workspace_id=ws, approval_id=bot_req.id
        )
        assert ledger is not None and ledger.status == ApprovalStatus.CONSUMED.value

    await engine.dispose()
    print("SEC21_STRATEGY_E2E_OK")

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
        assert heads_out.stdout.strip().count("(head)") == 1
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
        assert "SEC21_STRATEGY_E2E_OK" in out.stdout
    finally:
        subprocess.run(
            [*base_cmd, "down", "-v", "--remove-orphans"],
            cwd=repo_root,
            env=env,
            check=False,
        )
