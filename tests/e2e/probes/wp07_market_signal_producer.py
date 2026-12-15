"""Fixture offline cho market producer, BotDecision và delivery Telegram giả."""

import json
import os
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

STATE = json.loads(os.environ["WP07M_STATE"])
WORKSPACE = UUID(STATE["workspace_id"])
MEMBERSHIP = UUID(STATE["membership_id"])
BINDING = UUID(STATE["binding_id"])
SUBSCRIPTION = UUID(STATE["subscription_id"])
ACCOUNT = UUID(STATE["account_id"])
ROOT_SETTINGS = UUID(STATE["root_settings_id"])
RISK_PROFILE = UUID(STATE["risk_profile_id"])
TG3_SIGNAL_WORKER_LEDGER_READS = frozenset({"fill", "position_event", "trade", "risk_reservation"})
BOT_CONFIG = UUID(STATE["bot_config_id"])
INSTRUMENT = UUID(STATE["instrument_id"])
NOW = datetime.fromisoformat(STATE["now"]).astimezone(UTC)


def _id(name: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"wp07-market-signal:{WORKSPACE}:{name}")


FILTERED_MEMBERSHIP = _id("filter-membership")
FILTERED_USER = _id("filter-user")
FILTERED_BINDING = _id("filter-binding")
FILTERED_SUBSCRIPTION = _id("filter-subscription")
REVIEWER_MEMBERSHIP = _id("reviewer-membership")
REVIEWER_USER = _id("reviewer-user")


def _connect() -> psycopg.Connection[Any]:
    password = Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]).read_text().strip()
    return psycopg.connect(
        host=os.environ.get("TRADING_BOT_DATABASE_HOST", "postgres"),
        dbname=os.environ.get("TRADING_BOT_DATABASE_NAME", "crypidian"),
        user=os.environ["TRADING_BOT_DATABASE_USER"],
        password=password,
        autocommit=True,
    )


def _admin_report_reader_connect() -> psycopg.Connection[Any]:
    """Mở kết nối reader báo cáo để kiểm tra policy PostgreSQL hiện hành."""
    password = (
        Path(os.environ["TRADING_BOT_ADMIN_REPORT_READER_DATABASE_PASSWORD_FILE"])
        .read_text()
        .strip()
    )
    return psycopg.connect(
        host=os.environ.get("TRADING_BOT_DATABASE_HOST", "postgres"),
        dbname=os.environ.get("TRADING_BOT_DATABASE_NAME", "crypidian"),
        user=os.environ["TRADING_BOT_ADMIN_REPORT_READER_DATABASE_USER"],
        password=password,
        autocommit=True,
    )


def _insert(connection: psycopg.Connection[Any], table: str, **values: Any) -> None:
    values.setdefault("id", uuid4())
    query = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
        sql.Identifier(table),
        sql.SQL(",").join(map(sql.Identifier, values)),
        sql.SQL(",").join(sql.Placeholder() for _ in values),
    )
    connection.execute(query, tuple(values.values()))


def _seed(connection: psycopg.Connection[Any]) -> dict[str, Any]:
    owner_user = _id("owner-user")
    if not STATE.get("workspace_exists", False):
        connection.execute(
            "INSERT INTO workspace (id, name, slug, mode, status) "
            "VALUES (%s, 'WP07 market signal E2E', %s, 'PAPER', 'ACTIVE')",
            (WORKSPACE, "wp07-market-signal-" + WORKSPACE.hex[:12]),
        )
    _insert(
        connection,
        "user_account",
        id=owner_user,
        email_normalized=f"wp07-market-{WORKSPACE.hex[:12]}@example.invalid",
        password_hash="e2e-unused",
        status="ACTIVE",
    )
    _insert(
        connection,
        "user_membership",
        id=MEMBERSHIP,
        workspace_id=WORKSPACE,
        user_id=owner_user,
        status="ACTIVE",
    )
    _insert(
        connection,
        "user_account",
        id=REVIEWER_USER,
        email_normalized=f"wp07-reviewer-{WORKSPACE.hex[:12]}@example.invalid",
        password_hash="e2e-unused",
        status="ACTIVE",
    )
    _insert(
        connection,
        "user_membership",
        id=REVIEWER_MEMBERSHIP,
        workspace_id=WORKSPACE,
        user_id=REVIEWER_USER,
        status="ACTIVE",
    )
    _insert(
        connection,
        "role_binding",
        id=_id("reviewer-role"),
        workspace_id=WORKSPACE,
        membership_id=REVIEWER_MEMBERSHIP,
        role="analyst_reviewer",
    )
    _insert(
        connection,
        "role_binding",
        id=_id("owner-role"),
        workspace_id=WORKSPACE,
        membership_id=MEMBERSHIP,
        role="owner",
    )
    _insert(
        connection,
        "trading_account",
        id=ACCOUNT,
        workspace_id=WORKSPACE,
        name="WP07 signal-only PAPER account",
        venue="binance_usdm",
        mode="PAPER",
        environment="local",
        status="ENABLED",
        max_notional=Decimal("10000"),
    )
    bot_id = connection.execute(
        "SELECT id FROM bot_instance WHERE workspace_id=%s AND trading_account_id=%s",
        (WORKSPACE, ACCOUNT),
    ).fetchone()[0]
    connection.execute(
        "UPDATE bot_instance SET status='ENABLED' WHERE workspace_id=%s AND id=%s",
        (WORKSPACE, bot_id),
    )
    hard_caps = {
        "schema_version": 1,
        "hard_caps": {
            "max_aggregate_open_risk": "250",
            "max_notional": "10000",
            "max_leverage": "5",
            "max_positions": 2,
            "max_symbol_notional": "2000",
            "max_concentration_fraction": "0.2",
            "max_daily_loss": "200",
            "max_rolling_loss": "500",
            "max_account_age_seconds": 86400,
            "max_data_age_seconds": 7200,
        },
    }
    _insert(
        connection,
        "risk_profile_version",
        id=RISK_PROFILE,
        workspace_id=WORKSPACE,
        name="WP07 signal E2E risk",
        version=1,
        max_risk_fraction=Decimal("0.01"),
        max_open_risk_fraction=Decimal("1.0"),
        settings=Jsonb(hard_caps),
        is_active=True,
    )
    from trading_bot.adapters.database.repositories.workspace_settings import (
        canonical_settings,
        settings_hash,
    )
    from trading_bot.config.bot_settings import BotConfigOverlay, canonical_overlay, overlay_hash
    from trading_bot.config.workspace_settings import WorkspaceSettings
    from trading_bot.domain.strategy.registry import StrategyRegistry

    settings = WorkspaceSettings.model_validate(
        {
            "schema_version": 1,
            "runtime": {"mode": "PAPER", "timezone": "UTC"},
            "market_data": {
                "venue": "BINANCE_USDM",
                "symbols": ["BTCUSDT"],
                "timeframes": ["1h", "4h"],
                "max_age_seconds": 7200,
            },
            "features": {
                "formula_version": "crypidian-features-v1",
                "sessions_timezone": "UTC",
            },
            "strategy": {
                "default_release": "h01-v1",
                "parameters": {},
                "entry_timeframe": "1h",
                "confirmation_timeframe": "4h",
            },
            "risk": {"profile_version_id": str(RISK_PROFILE)},
            "paper_execution": {
                "quote_asset": "USDT",
                "starting_equity": "10000",
                "fee_schedule_version": "paper-fees-v1",
                "fill_model": "next_bar_with_adverse_costs",
            },
        }
    )
    settings_payload = canonical_settings(settings)
    root_hash = settings_hash(settings_payload)
    effective_at = NOW - timedelta(days=1)
    _insert(
        connection,
        "workspace_settings_version",
        id=ROOT_SETTINGS,
        workspace_id=WORKSPACE,
        version=1,
        schema_version=1,
        settings_json=Jsonb(settings_payload),
        settings_hash=root_hash,
        status="PUBLISHED",
        revision=1,
        created_by=MEMBERSHIP,
        approved_by=MEMBERSHIP,
        published_at=effective_at,
        effective_at=effective_at,
    )
    release = StrategyRegistry().get_release("h01-v1")
    _insert(
        connection,
        "strategy_release",
        id=_id("h01-release"),
        workspace_id=WORKSPACE,
        name="h01-v1",
        version=1,
        status="PUBLISHED",
        recipe=Jsonb({}),
        content_hash=release.content_hash,
    )
    overlay = canonical_overlay(
        BotConfigOverlay.model_validate(
            {
                "schema_version": 1,
                "strategy": {"release_id": "h01-v1"},
                "universe": {"symbols": ["BTCUSDT"]},
            }
        )
    )
    _insert(
        connection,
        "bot_config_version",
        id=BOT_CONFIG,
        workspace_id=WORKSPACE,
        bot_id=bot_id,
        account_id=ACCOUNT,
        version=1,
        schema_version=1,
        overlay_json=Jsonb(overlay),
        overlay_hash=overlay_hash(overlay),
        base_settings_version_id=ROOT_SETTINGS,
        base_settings_hash=root_hash,
        status="DRAFT",
        revision=1,
        created_by=MEMBERSHIP,
        updated_by=MEMBERSHIP,
    )
    connection.execute(
        "UPDATE bot_config_version SET status='PUBLISHED', approved_by=%s, "
        "published_at=%s, effective_at=%s WHERE workspace_id=%s AND id=%s",
        (MEMBERSHIP, effective_at, effective_at, WORKSPACE, BOT_CONFIG),
    )
    _insert(
        connection,
        "telegram_binding",
        id=BINDING,
        workspace_id=WORKSPACE,
        membership_id=MEMBERSHIP,
        telegram_user_id="987654321",
        verified_at=NOW - timedelta(minutes=1),
        revoked_at=None,
    )
    _insert(
        connection,
        "telegram_signal_subscription",
        id=SUBSCRIPTION,
        workspace_id=WORKSPACE,
        membership_id=MEMBERSHIP,
        bot_id=bot_id,
        telegram_binding_id=BINDING,
        telegram_chat_id=987654321,
        enabled=True,
    )
    _insert(
        connection,
        "user_account",
        id=FILTERED_USER,
        email_normalized=f"wp07-market-filter-{WORKSPACE.hex[:12]}@example.invalid",
        password_hash="e2e-unused",
        status="ACTIVE",
    )
    _insert(
        connection,
        "user_membership",
        id=FILTERED_MEMBERSHIP,
        workspace_id=WORKSPACE,
        user_id=FILTERED_USER,
        status="ACTIVE",
    )
    _insert(
        connection,
        "role_binding",
        id=_id("filter-role"),
        workspace_id=WORKSPACE,
        membership_id=FILTERED_MEMBERSHIP,
        role="operator",
    )
    _insert(
        connection,
        "telegram_binding",
        id=FILTERED_BINDING,
        workspace_id=WORKSPACE,
        membership_id=FILTERED_MEMBERSHIP,
        telegram_user_id="987654322",
        verified_at=NOW - timedelta(minutes=1),
        revoked_at=None,
    )
    _insert(
        connection,
        "telegram_signal_subscription",
        id=FILTERED_SUBSCRIPTION,
        workspace_id=WORKSPACE,
        membership_id=FILTERED_MEMBERSHIP,
        bot_id=bot_id,
        telegram_binding_id=FILTERED_BINDING,
        telegram_chat_id=987654322,
        enabled=True,
    )
    _insert(
        connection,
        "market_instrument",
        id=INSTRUMENT,
        workspace_id=WORKSPACE,
        source="BINANCE_USDM",
        idempotency_key="wp07-market-signal-instrument",
        symbol="BTCUSDT",
        base_asset="BTC",
        quote_asset="USDT",
        tick_size=Decimal("0.1"),
        quantity_step=Decimal("0.001"),
        min_notional=Decimal("5"),
        status="TRADING",
        revision=1,
        checksum="a" * 64,
        supersedes_id=None,
        event_at=NOW - timedelta(days=1),
        received_at=NOW - timedelta(days=1),
        available_at=NOW - timedelta(days=1),
    )
    if STATE.get("skip_bars", False):
        backfill_shadow_id = None
    else:
        # h01-v1 cần 600 nến cho warm-up; giữ thêm nến đệm để kiểm revision/backfill.
        backfill_shadow_id = _seed_bars(connection, "1h", timedelta(hours=1), 606, h1=True)
        _seed_bars(connection, "4h", timedelta(hours=4), 605, h1=False)
    return {
        "bot_id": str(bot_id),
        "instrument_id": str(INSTRUMENT),
        "backfill_shadow_id": str(backfill_shadow_id),
        "feature_snapshot_count_before": 0,
    }


def _seed_bars(
    connection: psycopg.Connection[Any],
    timeframe: str,
    interval: timedelta,
    count: int,
    *,
    h1: bool,
) -> UUID | None:
    final_close_time = NOW - timedelta(seconds=3)
    final_open_time = final_close_time - interval + timedelta(microseconds=1)
    first_open_time = final_open_time - (count - 1) * interval
    closes = (
        [300.0 - index * 0.1 for index in range(count - 1)] + [300.0 - (count - 2) * 0.1 + 50.0]
        if h1
        else [200.0 + index * 0.5 for index in range(count)]
    )
    latest: tuple[UUID, datetime, datetime, float] | None = None
    for index, close in enumerate(closes):
        opened = first_open_time + index * interval
        closed = opened + interval - timedelta(microseconds=1)
        previous = closes[index - 1] if index > 0 else close
        open_price = previous if h1 and index > 0 else close
        high = max(open_price, close) + 1.0
        low = min(open_price, close) - 1.0
        if low <= 0:
            raise AssertionError("Fixture giá phải dương.")
        available = closed + timedelta(seconds=1)
        bar_id = _id(f"bar-{timeframe}-{index}")
        _insert(
            connection,
            "market_bar",
            id=bar_id,
            workspace_id=WORKSPACE,
            instrument_id=INSTRUMENT,
            symbol="BTCUSDT",
            timeframe=timeframe,
            source="BINANCE_USDM",
            logical_key=f"BTCUSDT:{timeframe}:{opened.isoformat()}",
            idempotency_key=f"wp07-market-signal:{timeframe}:{index}",
            revision=1,
            checksum=f"{index:064x}",
            supersedes_id=None,
            raw_reference_id=None,
            source_cursor=f"fixture:{timeframe}:{index}",
            open_time=opened,
            close_time=closed,
            event_at=closed,
            received_at=closed + timedelta(milliseconds=500),
            available_at=available,
            open=Decimal(str(open_price)),
            high=Decimal(str(high)),
            low=Decimal(str(low)),
            close=Decimal(str(close)),
            volume=Decimal("100"),
            is_closed=True,
        )
        if h1 and index == 10:
            _insert(
                connection,
                "market_bar",
                id=_id("bar-1h-10-revision-2"),
                workspace_id=WORKSPACE,
                instrument_id=INSTRUMENT,
                symbol="BTCUSDT",
                timeframe="1h",
                source="BINANCE_USDM",
                logical_key=f"BTCUSDT:{timeframe}:{opened.isoformat()}",
                idempotency_key="wp07-market-signal:1h:10:revision-2",
                revision=2,
                checksum="c" * 64,
                supersedes_id=bar_id,
                raw_reference_id=None,
                source_cursor="fixture:1h:10:revision-2",
                open_time=opened,
                close_time=closed,
                event_at=closed,
                received_at=closed + timedelta(seconds=1),
                available_at=closed + timedelta(milliseconds=1500),
                open=Decimal(str(open_price)),
                high=Decimal(str(high)),
                low=Decimal(str(low)),
                close=Decimal(str(close)),
                volume=Decimal("100"),
                is_closed=True,
            )
        if index == count - 1:
            latest = (bar_id, opened, closed, close)
    if h1:
        assert latest is not None
        _live_id, opened, closed, live_close = latest
        # Низший приоритет, nhưng available_at và revision cao hơn để kiểm đúng source preference.
        shadow_id = _id("backfill-shadow-latest")
        shadow_close = live_close - 100
        _insert(
            connection,
            "market_bar",
            id=shadow_id,
            workspace_id=WORKSPACE,
            instrument_id=INSTRUMENT,
            symbol="BTCUSDT",
            timeframe=timeframe,
            source="BINANCE_USDM_REST_BACKFILL",
            logical_key=f"REST_BACKFILL:BTCUSDT:{timeframe}:{opened.isoformat()}",
            idempotency_key=f"wp07-market-signal-backfill-shadow:{timeframe}",
            revision=99,
            checksum="b" * 64,
            supersedes_id=None,
            raw_reference_id=None,
            source_cursor=f"backfill-shadow:{timeframe}",
            open_time=opened,
            close_time=closed,
            event_at=closed,
            received_at=NOW - timedelta(milliseconds=750),
            available_at=NOW - timedelta(milliseconds=500),
            open=Decimal(str(shadow_close - 1)),
            high=Decimal(str(shadow_close + 1)),
            low=Decimal(str(shadow_close - 2)),
            close=Decimal(str(shadow_close)),
            volume=Decimal("100"),
            is_closed=True,
        )
        return shadow_id
    return None


def _produce() -> dict[str, Any]:
    import asyncio

    # app tạo FastAPI instance ở import-time; fixture cần override UUID Compose trước import.
    os.environ["TRADING_BOT_MARKET_SIGNAL_WORKSPACE_ID"] = str(WORKSPACE)

    from fastapi.testclient import TestClient

    from trading_bot.adapters.database.engine import (
        create_database_engine,
        create_session_factory,
        database_url_from_secret,
    )
    from trading_bot.app import create_app
    from trading_bot.application.bot_decision_contexts import EffectiveBotDecisionContextProvider
    from trading_bot.application.market_signal_composition import (
        SignalExclusionRecorder,
        SignalRuntimeGate,
    )
    from trading_bot.config.settings import AppSettings

    settings = AppSettings()
    engine = create_database_engine(
        database_url_from_secret(
            username=os.environ["TRADING_BOT_DATABASE_USER"],
            password_file=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]),
            host="postgres",
            database="crypidian",
        )
    )
    sessions = create_session_factory(engine)
    provider = EffectiveBotDecisionContextProvider(
        sessions,
        runtime_gate=SignalRuntimeGate(),
        exclusion_recorder=SignalExclusionRecorder(),
    )
    eligibility = asyncio.run(provider.eligibility(workspace_id=WORKSPACE, as_of=datetime.now(UTC)))
    asyncio.run(engine.dispose())

    application = create_app(settings)
    with TestClient(application) as client:
        deadline = time.monotonic() + 30
        worker = application.state.market_signal_worker
        while not worker.last_tick_succeeded and time.monotonic() < deadline:
            time.sleep(0.05)
        assert worker.last_tick_succeeded, worker.last_error_code
        readiness = client.get("/health/ready")
        assert readiness.status_code == 200, readiness.text
        result = worker.last_scan_result
        assert result is not None
        return {
            "decision_count": result.decision_count,
            "dispatched_count": result.dispatched_count,
            "stale_count": result.stale_count,
            "unusable_count": result.unusable_count,
            "expired_count": result.expired_count,
            "no_context_count": result.no_context_count,
            "duplicate_count": result.duplicate_count,
            "workspace_id": str(WORKSPACE),
            "eligible_context_count": len(eligibility.contexts),
            "exclusions": [item.reason_code for item in eligibility.exclusions],
        }


def _deliver() -> dict[str, Any]:
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from trading_bot.adapters.database.engine import (
        create_database_engine,
        database_url_from_secret,
    )
    from trading_bot.adapters.telegram.recording_sender import RecordingTelegramSender
    from trading_bot.workers.telegram_signal_worker import TelegramSignalDeliveryWorker

    engine = create_database_engine(
        database_url_from_secret(
            username=os.environ["TRADING_BOT_DATABASE_USER"],
            password_file=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]),
            host="postgres",
            database="crypidian",
        )
    )
    sender = RecordingTelegramSender()
    worker = TelegramSignalDeliveryWorker(
        session_factory=async_sessionmaker(engine, expire_on_commit=False),
        workspace_id=WORKSPACE,
        sender=sender,
        worker_id="wp07-market-signal-e2e",
        max_candidate_age=timedelta(hours=2),
    )
    try:
        sent = asyncio.run(worker.tick())
        messages = sender.messages
        return {
            "sent": sent,
            "messages": len(messages),
            "recipient_chat_ids": [chat_id for chat_id, _ in messages],
            "message_contains_reference_only": all(
                "KHÔNG PHẢI LỆNH" in content for _, content in messages
            ),
        }
    finally:
        asyncio.run(engine.dispose())


def _throttle() -> dict[str, Any]:
    """TG-2: kiểm chống spam trên PostgreSQL thật bằng role signal-worker (RLS, advisory lock)."""
    import asyncio
    from types import SimpleNamespace
    from uuid import uuid4

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from trading_bot.adapters.database.engine import (
        create_database_engine,
        database_url_from_secret,
    )
    from trading_bot.adapters.database.repositories.telegram_signals import (
        TelegramSignalRepository,
    )
    from trading_bot.application.telegram_signals import SignalThrottlePolicy

    engine = create_database_engine(
        database_url_from_secret(
            username=os.environ["TRADING_BOT_DATABASE_USER"],
            password_file=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]),
            host="postgres",
            database="crypidian",
        )
    )
    bot_id = UUID(STATE["bot_id"])

    async def run() -> dict[str, Any]:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        reasons: dict[str, str | None] = {}
        async with sessions() as session, session.begin():
            await session.execute(
                text(
                    "SELECT set_config('app.workspace_id', :w, true), "
                    "set_config('app.bot_id', :b, true)"
                ),
                {"w": str(WORKSPACE), "b": str(bot_id)},
            )
            repository = TelegramSignalRepository(session)
            candidates = await repository.recent_candidates(
                workspace_id=WORKSPACE, bot_id=bot_id, created_after=NOW - timedelta(days=30)
            )
            assert len(candidates) == 1, candidates
            # Delivery giả định thứ hai của cùng subscription cho cùng tín hiệu (chưa lưu).
            pending = SimpleNamespace(id=uuid4(), subscription_id=SUBSCRIPTION)
            cases = {
                "duplicate": SignalThrottlePolicy(),
                "hourly_cap": SignalThrottlePolicy(cooldown=timedelta(0), max_per_hour=1),
                "allowed": SignalThrottlePolicy(cooldown=timedelta(0), max_per_hour=2),
            }
            for name, policy in cases.items():
                reasons[name] = await repository._throttle_reason(
                    workspace_id=WORKSPACE,
                    bot_id=bot_id,
                    delivery=pending,  # type: ignore[arg-type]
                    candidate=candidates[0],
                    chat_id=987654321,
                    now=datetime.now(UTC),
                    policy=policy,
                )
            constraint = await session.scalar(
                text(
                    "SELECT string_agg(pg_get_constraintdef(oid), ' ') FROM pg_constraint "
                    "WHERE conrelid = 'telegram_signal_delivery'::regclass AND contype = 'c'"
                )
            )
        return {**reasons, "suppressed_allowed": "SUPPRESSED" in str(constraint)}

    try:
        return asyncio.run(run())
    finally:
        asyncio.run(engine.dispose())


def _prepare_filter_change() -> dict[str, Any]:
    with _connect() as connection:
        decision_id = connection.execute(
            "SELECT id FROM bot_decision WHERE workspace_id=%s AND status='CANDIDATE'",
            (WORKSPACE,),
        ).fetchone()
        assert decision_id is not None
        _insert(
            connection,
            "telegram_signal_delivery",
            id=_id("pending-filtered-delivery"),
            workspace_id=WORKSPACE,
            bot_id=UUID(STATE["bot_id"]),
            subscription_id=FILTERED_SUBSCRIPTION,
            decision_id=decision_id[0],
            status="PENDING",
            attempts=0,
            available_at=NOW - timedelta(seconds=1),
        )
        connection.execute(
            "UPDATE telegram_signal_subscription SET symbols=%s WHERE workspace_id=%s AND id=%s",
            (Jsonb(["ETHUSDT"]), WORKSPACE, FILTERED_SUBSCRIPTION),
        )
    return {"pending_receipt_seeded": True, "filter_changed": True}


def _verify() -> dict[str, Any]:
    with _connect() as connection:

        def count(table: str, where: str) -> int:
            return int(
                connection.execute(
                    sql.SQL("SELECT count(*) FROM {} WHERE {}").format(
                        sql.Identifier(table), sql.SQL(where)
                    ),
                    (WORKSPACE,),
                ).fetchone()[0]
            )

        candidate_count = count("bot_decision", "workspace_id = %s AND status = 'CANDIDATE'")
        sent_count = count("telegram_signal_delivery", "workspace_id = %s AND status = 'SENT'")
        filtered_count = count(
            "telegram_signal_delivery", "workspace_id = %s AND status = 'FILTERED'"
        )
        pending_evidence_count = count(
            "outbox_event",
            "workspace_id = %s AND event_type = 'signal.evidence.recorded.v1' "
            "AND status = 'PENDING'",
        )
        order_counts = {
            table: count(table, "workspace_id = %s")
            for table in ("order_intent", "fill", "trade", "risk_reservation")
        }
        for role in ("crypidian_market_signal_worker", "crypidian_signal_worker"):
            for table in (
                "order_intent",
                "exchange_order",
                "fill",
                "position_event",
                "trade",
                "trade_cost",
                "risk_reservation",
                "venue_order_intent",
            ):
                for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE"):
                    assert not connection.execute(
                        "SELECT has_table_privilege(%s, %s, %s)",
                        (role, table, privilege),
                    ).fetchone()[0], (role, table, privilege)
                    if privilege in ("SELECT", "INSERT", "UPDATE"):
                        # TG-3 (migration d5f7b9c1e3a6): signal-worker chỉ được SELECT theo cột
                        # trên ledger PAPER để dựng tin kết quả; mọi quyền ghi vẫn bị cấm.
                        tg3_read = (
                            role == "crypidian_signal_worker"
                            and privilege == "SELECT"
                            and table in TG3_SIGNAL_WORKER_LEDGER_READS
                        )
                        assert (
                            connection.execute(
                                "SELECT has_any_column_privilege(%s, %s, %s)",
                                (role, table, privilege),
                            ).fetchone()[0]
                            is tg3_read
                        ), (role, table, privilege)
        assert not connection.execute(
            "SELECT has_table_privilege('crypidian_signal_worker', 'market_bar', 'SELECT')"
        ).fetchone()[0]
        assert not connection.execute(
            "SELECT has_table_privilege('crypidian_signal_worker', "
            "'shared_signal_evidence', 'INSERT')"
        ).fetchone()[0]
        assert not connection.execute(
            "SELECT has_table_privilege('crypidian_market_signal_worker', "
            "'telegram_signal_delivery', 'INSERT')"
        ).fetchone()[0]
        assert not connection.execute(
            "SELECT has_table_privilege('crypidian_market_signal_worker', "
            "'telegram_signal_subscription', 'SELECT')"
        ).fetchone()[0]
        assert candidate_count == 1, candidate_count
        assert sent_count == 1, sent_count
        assert filtered_count == 1, filtered_count
        filtered_receipt = connection.execute(
            "SELECT status, attempts, last_error_code FROM telegram_signal_delivery "
            "WHERE workspace_id=%s AND subscription_id=%s",
            (WORKSPACE, FILTERED_SUBSCRIPTION),
        ).fetchone()
        assert filtered_receipt == ("FILTERED", 0, "SUBSCRIPTION_FILTER_MISMATCH")
        assert pending_evidence_count == 0, pending_evidence_count
        assert set(order_counts.values()) == {0}, order_counts
        decision_snapshot = connection.execute(
            "SELECT f.input_event_ids FROM bot_decision d "
            "JOIN shared_signal_evidence e ON e.workspace_id=d.workspace_id "
            "AND e.id=d.evidence_id JOIN feature_snapshot f "
            "ON f.workspace_id=e.workspace_id AND f.snapshot_id=e.feature_snapshot_id "
            "WHERE d.workspace_id=%s AND d.status='CANDIDATE'",
            (WORKSPACE,),
        ).fetchone()
        assert decision_snapshot is not None
        assert STATE["backfill_shadow_id"] not in decision_snapshot[0]
        source_lineage = connection.execute(
            """SELECT decision.id, decision.payload->>'decision_snapshot_id',
                      count(source_bar.id)::integer,
                      count(DISTINCT source_bar.timeframe)::integer,
                      min(source_bar.snapshot_timeframe_count),
                      max(source_bar.snapshot_timeframe_count),
                      count(*) FILTER (WHERE source_bar.decision_snapshot_id
                          IS DISTINCT FROM decision.payload->>'decision_snapshot_id')::integer,
                      count(*) FILTER (WHERE market_bar.id IS NULL)::integer
                 FROM bot_decision AS decision
                 JOIN bot_decision_source_bar AS source_bar
                   ON source_bar.workspace_id=decision.workspace_id
                  AND source_bar.bot_id=decision.bot_id
                  AND source_bar.bot_decision_id=decision.id
                 LEFT JOIN market_bar
                   ON market_bar.workspace_id=source_bar.workspace_id
                  AND market_bar.id=source_bar.market_bar_id
                WHERE decision.workspace_id=%s AND decision.status='CANDIDATE'
                GROUP BY decision.id""",
            (WORKSPACE,),
        ).fetchone()
        assert source_lineage is not None
        (
            decision_id,
            decision_snapshot_id,
            bar_count,
            timeframe_count,
            min_timeframes,
            max_timeframes,
            snapshot_mismatches,
            missing_bars,
        ) = source_lineage
        assert isinstance(decision_snapshot_id, str)
        assert len(decision_snapshot_id) == 64
        source_groups = connection.execute(
            """SELECT count(*)::integer,
                      count(*) FILTER (WHERE actual_count <> expected_count
                          OR min_ordinal <> 0 OR max_ordinal <> actual_count - 1
                          OR digest_count <> 1)::integer
                 FROM (
                    SELECT timeframe, count(*)::integer AS actual_count,
                           min(ordinal) AS min_ordinal, max(ordinal) AS max_ordinal,
                           min(timeframe_bar_count) AS expected_count,
                           count(DISTINCT source_event_digest)::integer AS digest_count
                      FROM bot_decision_source_bar
                     WHERE workspace_id=%s AND bot_decision_id=%s
                     GROUP BY timeframe
                 ) AS groups_by_timeframe""",
            (WORKSPACE, decision_id),
        ).fetchone()
        assert source_groups == (timeframe_count, 0), source_groups
        score_event_count = int(
            connection.execute(
                "SELECT count(*) FROM learning_score_event "
                "WHERE workspace_id=%s AND bot_decision_id=%s",
                (WORKSPACE, decision_id),
            ).fetchone()[0]
        )
        assert bar_count > 0
        assert timeframe_count == min_timeframes == max_timeframes
        assert snapshot_mismatches == 0
        assert missing_bars == 0
        assert score_event_count == 0
        for privilege, expected in (
            ("SELECT", True),
            ("INSERT", True),
            ("UPDATE", False),
            ("DELETE", False),
            ("TRUNCATE", False),
        ):
            actual = connection.execute(
                "SELECT has_table_privilege('crypidian_market_signal_worker', "
                "'bot_decision_source_bar', %s)",
                (privilege,),
            ).fetchone()[0]
            assert actual is expected, (privilege, actual)
        rls = connection.execute(
            "SELECT relrowsecurity AND relforcerowsecurity FROM pg_class "
            "WHERE oid='bot_decision_source_bar'::regclass"
        ).fetchone()
        assert rls == (True,)
        selected_revision = connection.execute(
            """SELECT source_bar.id, source_bar.workspace_id, source_bar.bot_id,
                      source_bar.bot_decision_id, source_bar.decision_snapshot_id,
                      source_bar.timeframe, source_bar.feature_snapshot_id,
                      source_bar.source_event_digest, source_bar.ordinal,
                      source_bar.timeframe_bar_count, source_bar.snapshot_timeframe_count,
                      current_bar.id, current_bar.supersedes_id
                 FROM bot_decision_source_bar AS source_bar
                 JOIN market_bar AS current_bar
                   ON current_bar.workspace_id=source_bar.workspace_id
                  AND current_bar.id=source_bar.market_bar_id
                WHERE source_bar.workspace_id=%s AND source_bar.bot_decision_id=%s
                  AND current_bar.revision=2
                LIMIT 1""",
            (WORKSPACE, decision_id),
        ).fetchone()
        assert selected_revision is not None
        from trading_bot.application.backtest_dataset_manifest import MarketBarIdentityMetadata
        from trading_bot.application.decision_snapshot_builder import (
            canonical_market_bar_metadata_event_id,
        )
        from trading_bot.domain.market.models import MarketBarSourceIdentity

        old_bar = connection.execute(
            """SELECT id, workspace_id, logical_key, revision, supersedes_id,
                      checksum, raw_reference_id, source, symbol, timeframe,
                      open_time, close_time, available_at, is_closed
                 FROM market_bar WHERE workspace_id=%s AND id=%s""",
            (WORKSPACE, selected_revision[12]),
        ).fetchone()
        assert old_bar is not None

        def identity_metadata(row: tuple[object, ...]) -> MarketBarIdentityMetadata:
            return MarketBarIdentityMetadata(
                source_identity=MarketBarSourceIdentity(
                    workspace_id=row[1],
                    record_id=row[0],
                    logical_key=row[2],
                    revision=row[3],
                    supersedes_record_id=row[4],
                    checksum=row[5],
                ),
                source=row[7],
                symbol=row[8],
                timeframe=row[9],
                open_time=row[10],
                close_time=row[11],
                available_at=row[12],
                is_closed=row[13],
                raw_reference=None if row[6] is None else str(row[6]),
            )

        old_metadata = identity_metadata(old_bar)
        old_event_id = canonical_market_bar_metadata_event_id(
            old_metadata,
            workspace_id=WORKSPACE,
        )
        current_bar = connection.execute(
            """SELECT id, workspace_id, logical_key, revision, supersedes_id,
                      checksum, raw_reference_id, source, symbol, timeframe,
                      open_time, close_time, available_at, is_closed
                 FROM market_bar WHERE workspace_id=%s AND id=%s""",
            (WORKSPACE, selected_revision[11]),
        ).fetchone()
        assert current_bar is not None
        current_event_id = canonical_market_bar_metadata_event_id(
            identity_metadata(current_bar),
            workspace_id=WORKSPACE,
        )
        connection.execute(
            "SELECT set_config('app.workspace_id', %s, false), set_config('app.bot_id', %s, false)",
            (str(WORKSPACE), str(selected_revision[2])),
        )

        def expect_insert_denied(values: tuple[object, ...], marker: str) -> None:
            try:
                connection.execute(
                    """INSERT INTO bot_decision_source_bar
                       (id, workspace_id, bot_id, bot_decision_id, decision_snapshot_id,
                        timeframe, feature_snapshot_id, market_bar_id, source_event_id,
                        source_event_digest, ordinal, timeframe_bar_count,
                        snapshot_timeframe_count)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    values,
                )
            except Exception as error:
                message = getattr(getattr(error, "diag", None), "message_primary", "")
                assert marker in message, (marker, message)
                return
            raise AssertionError(f"INSERT đáng lẽ phải bị từ chối: {marker}")

        base_link = (
            selected_revision[1],
            selected_revision[2],
            selected_revision[3],
            selected_revision[4],
            selected_revision[5],
            selected_revision[6],
            selected_revision[11],
            current_event_id,
            selected_revision[7],
            selected_revision[8],
            selected_revision[9],
            selected_revision[10],
        )
        expect_insert_denied(
            (uuid4(), *base_link[:7], "market-bar:" + "0" * 64, *base_link[8:]),
            "WP06_SOURCE_BAR_PARENT_TRANSACTION_MISMATCH",
        )
        expect_insert_denied(
            (uuid4(), uuid4(), *base_link[1:]),
            "WP06_SOURCE_BAR_PARENT_TRANSACTION_MISMATCH",
        )
        expect_insert_denied(
            (uuid4(), *base_link[:6], old_bar[0], old_event_id, *base_link[8:]),
            "WP06_SOURCE_BAR_PARENT_TRANSACTION_MISMATCH",
        )

        for statement in (
            "UPDATE bot_decision_source_bar SET source_event_id=source_event_id WHERE id=%s",
            "DELETE FROM bot_decision_source_bar WHERE id=%s",
        ):
            try:
                connection.execute(statement, (selected_revision[0],))
            except Exception as error:
                message = getattr(getattr(error, "diag", None), "message_primary", "")
                assert "WP06_SOURCE_BAR_APPEND_ONLY" in message, message
            else:
                raise AssertionError("Ledger source bar phải append-only.")
        final_bar_count = int(
            connection.execute(
                "SELECT count(*) FROM bot_decision_source_bar "
                "WHERE workspace_id=%s AND bot_decision_id=%s",
                (WORKSPACE, decision_id),
            ).fetchone()[0]
        )
        assert final_bar_count == bar_count
        return {
            "candidates": candidate_count,
            "sent_receipts": sent_count,
            "filtered_receipts": filtered_count,
            "pending_mismatch_was_filtered_without_attempt": True,
            "pending_evidence": pending_evidence_count,
            "order_rows": order_counts,
            "live_source_preferred_over_backfill": True,
            "producer_has_no_execution_or_delivery_privilege": True,
            "delivery_has_no_market_or_evidence_write_privilege": True,
            "decision_source_bar_count": bar_count,
            "decision_source_timeframes": timeframe_count,
            "baseline_decision_source_lineage_complete": True,
            "decision_source_bar_acl_append_only": True,
            "decision_source_bar_rls_forced": True,
            "decision_source_event_mismatch_denied": True,
            "decision_source_cross_workspace_denied": True,
            "decision_source_old_revision_denied": True,
            "decision_source_bar_trigger_append_only": True,
        }


# --- CRY-430: chấm kết quả tín hiệu bằng nến đã đóng sau tín hiệu ---------------------------


def _engine_sessions() -> tuple[Any, Any]:
    from trading_bot.adapters.database.engine import (
        create_database_engine,
        create_session_factory,
        database_url_from_secret,
    )

    engine = create_database_engine(
        database_url_from_secret(
            username=os.environ["TRADING_BOT_DATABASE_USER"],
            password_file=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]),
            host="postgres",
            database="crypidian",
        )
    )
    return engine, create_session_factory(engine)


def _candidate_row(connection: psycopg.Connection[Any]) -> tuple[UUID, UUID, dict[str, Any]]:
    row = connection.execute(
        "SELECT id, bot_id, payload->'candidate' FROM bot_decision "
        "WHERE workspace_id=%s AND status='CANDIDATE' ORDER BY created_at LIMIT 1",
        (WORKSPACE,),
    ).fetchone()
    assert row is not None, "Cần một tín hiệu CANDIDATE từ phase produce."
    return row[0], row[1], dict(row[2])


def _outcome_seed(connection: psycopg.Connection[Any]) -> dict[str, Any]:
    """Nến 1h liền sau tín hiệu: nến 1 đi ngang, nến 2 chạm TP1, nến 3 chạm TP2, rồi đi ngang."""
    from trading_bot.domain.strategy.signal_outcome import levels_from_candidate

    decision_id, bot_id, candidate = _candidate_row(connection)
    levels = levels_from_candidate(candidate)
    signal_at = datetime.fromisoformat(str(candidate["signal_at"]).replace("Z", "+00:00"))
    entry, risk, sign = levels.entry, levels.risk, levels.sign
    tp2 = levels.tp2 if levels.tp2 is not None else levels.tp1 + sign * risk
    plan = [  # (giá mở, giá thuận lợi nhất, giá bất lợi nhất, giá đóng)
        (entry, entry + sign * risk / 5, entry - sign * risk / 5, entry),
        (entry, levels.tp1 + sign * risk / 10, entry - sign * risk * 3 / 10, levels.tp1),
        (levels.tp1, tp2 + sign * risk / 10, levels.tp1 - sign * risk / 10, tp2),
        (tp2, tp2 + sign * risk / 10, tp2 - sign * risk / 10, tp2),
        (tp2, tp2 + sign * risk / 10, tp2 - sign * risk / 10, tp2),
        (tp2, tp2 + sign * risk / 10, tp2 - sign * risk / 10, tp2),
    ]
    for index, (open_price, favorable, adverse, close) in enumerate(plan):
        opened = signal_at + timedelta(microseconds=1) + index * timedelta(hours=1)
        closed = opened + timedelta(hours=1) - timedelta(microseconds=1)
        prices = (favorable, adverse, open_price, close)
        _insert(
            connection,
            "market_bar",
            id=_id(f"fwd-1h-{index}"),
            workspace_id=WORKSPACE,
            instrument_id=INSTRUMENT,
            symbol="BTCUSDT",
            timeframe="1h",
            source="BINANCE_USDM",
            logical_key=f"BTCUSDT:1h:{opened.isoformat()}",
            idempotency_key=f"wp07-market-signal:fwd:1h:{index}",
            revision=1,
            checksum=f"{index + 4096:064x}",
            supersedes_id=None,
            raw_reference_id=None,
            source_cursor=f"fixture:fwd:1h:{index}",
            open_time=opened,
            close_time=closed,
            event_at=closed,
            received_at=closed + timedelta(milliseconds=500),
            available_at=closed + timedelta(seconds=1),
            open=open_price,
            high=max(prices),
            low=min(prices),
            close=close,
            volume=Decimal("100"),
            is_closed=True,
        )
    return {
        "decision_id": str(decision_id),
        "outcome_bot_id": str(bot_id),
        "signal_at": signal_at.isoformat(),
        "expected_tp1_r": str(levels.r_at(levels.tp1)),
    }


def _outcome_score() -> dict[str, Any]:
    """Chạy scorer bằng role market-signal-worker thật (RLS theo bot), kiểm idempotent + quyền."""
    import asyncio

    from trading_bot.application.signal_outcomes import SignalOutcomeScorer

    signal_at = datetime.fromisoformat(STATE["signal_at"])
    engine, sessions = _engine_sessions()
    scorer = SignalOutcomeScorer(sessions)

    async def run(now: datetime) -> dict[str, int]:
        result = await scorer.score_once(workspace_id=WORKSPACE, now=now)
        return {
            "examined": result.decisions_examined,
            "scored": result.scored,
            "pending": result.pending,
            "data_gap": result.data_gap,
            "invalid": result.invalid,
        }

    try:
        # Trước khi nến đầu đóng: chưa có gì để chấm (không nhìn trước).
        early = asyncio.run(run(signal_at + timedelta(minutes=30)))
        after_six = asyncio.run(run(signal_at + timedelta(hours=6, minutes=2)))
        repeat = asyncio.run(run(signal_at + timedelta(hours=6, minutes=2)))
        after_gap = asyncio.run(run(signal_at + timedelta(hours=31, minutes=1)))
        done = asyncio.run(run(signal_at + timedelta(hours=31, minutes=1)))
    finally:
        asyncio.run(engine.dispose())
    bot_id = UUID(STATE["outcome_bot_id"])
    with _connect() as connection:
        connection.execute("SELECT set_config('app.workspace_id', %s, false)", (str(WORKSPACE),))
        unscoped = connection.execute("SELECT count(*) FROM signal_outcome").fetchone()[0]
        connection.execute("SELECT set_config('app.bot_id', %s, false)", (str(bot_id),))
        scoped = connection.execute("SELECT count(*) FROM signal_outcome").fetchone()[0]
        try:
            connection.execute("UPDATE signal_outcome SET label = 1")
            update_denied = False
        except psycopg.errors.InsufficientPrivilege:
            update_denied = True
        try:
            connection.execute(
                "INSERT INTO signal_outcome (id, workspace_id, bot_id, decision_id, "
                "method_version, label_version, horizon_bars, status, symbol, timeframe, "
                "direction, strategy_id, strategy_release_id, signal_at, scored_at) VALUES "
                "(%s,%s,%s,%s,'x','x',7,'INVALID_SIGNAL','BTCUSDT','1h','long','H01','h01-v1',"
                "now(),now())",
                (uuid4(), WORKSPACE, uuid4(), UUID(STATE["decision_id"])),
            )
            foreign_bot_denied = False
        except psycopg.errors.InsufficientPrivilege:
            foreign_bot_denied = True
    return {
        "early": early,
        "after_six": after_six,
        "repeat": repeat,
        "after_gap": after_gap,
        "done": done,
        "unscoped_rows": unscoped,
        "scoped_rows": scoped,
        "update_denied": update_denied,
        "foreign_bot_insert_denied": foreign_bot_denied,
    }


def _outcome_verify(connection: psycopg.Connection[Any]) -> dict[str, Any]:
    """Đọc kết quả bằng migrator: hàng theo horizon, trigger append-only, khối Run Report."""
    import asyncio

    from trading_bot.application.run_report import load_run_report

    rows = connection.execute(
        "SELECT horizon_bars, status, first_touch, tp1_hit, tp2_hit, invalidated, "
        "bars_to_first_touch, outcome_r::text, label, same_bar_conflict, method_version "
        "FROM signal_outcome WHERE workspace_id=%s ORDER BY horizon_bars",
        (WORKSPACE,),
    ).fetchall()
    immutable: dict[str, str] = {}
    for verb, statement in (
        ("update", "UPDATE signal_outcome SET label = -1 WHERE workspace_id=%s"),
        ("delete", "DELETE FROM signal_outcome WHERE workspace_id=%s"),
    ):
        try:
            connection.execute(statement, (WORKSPACE,))
            immutable[verb] = "ALLOWED"
        except psycopg.errors.RaiseException as error:
            immutable[verb] = str(error).splitlines()[0]
    signal_at = datetime.fromisoformat(STATE["signal_at"])
    engine, sessions = _engine_sessions()
    try:
        report = asyncio.run(
            load_run_report(
                sessions,
                workspace_id=WORKSPACE,
                start=signal_at - timedelta(hours=1),
                end=signal_at + timedelta(hours=1),
                run_label="cry430-e2e",
            )
        ).payload
    finally:
        asyncio.run(engine.dispose())
    block = report["bots"][0]["signal_outcomes"]
    return {
        "rows": [
            {
                "horizon": row[0], "status": row[1], "first_touch": row[2], "tp1_hit": row[3],
                "tp2_hit": row[4], "invalidated": row[5], "bars_to_first_touch": row[6],
                "outcome_r": row[7], "label": row[8], "same_bar_conflict": row[9],
                "method": row[10],
            }
            for row in rows
        ],
        "immutable": immutable,
        "report_version": report["report_version"],
        "report_primary": block["by_horizon_bars"]["4"],
        "report_delivery": block["by_delivery"],
    }  # fmt: skip


def _outcome_admin() -> dict[str, Any]:
    """Kiểm tra UI đọc qua reader và admin-web không đọc/sửa raw outcome trực tiếp."""
    from fastapi.testclient import TestClient

    from trading_bot.app import create_app
    from trading_bot.auth.policy import Principal, Role
    from trading_bot.auth.router import current_identity
    from trading_bot.auth.service import AuthIdentity
    from trading_bot.config.settings import AppSettings

    engine, sessions = _engine_sessions()
    app = create_app(AppSettings(app_env="test"), session_factory=sessions)
    principal = Principal(
        user_id=_id("owner-user"),
        membership_id=MEMBERSHIP,
        workspace_id=WORKSPACE,
        roles=frozenset({Role.OWNER}),
        mfa_verified_at=datetime.now(UTC),
    )
    app.dependency_overrides[current_identity] = lambda: AuthIdentity(
        principal=principal, email="owner@example.test"
    )
    try:
        with TestClient(app) as client:
            primary = client.get("/admin/signal-outcomes?horizon=4&period=90")
            gap = client.get("/admin/signal-outcomes?horizon=24&period=90")
            other = client.get("/admin/signal-outcomes?horizon=4&symbol=ETHUSDT")
            owner_ai_analyses_status = client.get("/admin/ai-analyses").status_code
            operator = Principal(
                user_id=FILTERED_USER,
                membership_id=FILTERED_MEMBERSHIP,
                workspace_id=WORKSPACE,
                roles=frozenset({Role.OPERATOR}),
                mfa_verified_at=None,
            )
            app.dependency_overrides[current_identity] = lambda: AuthIdentity(
                principal=operator, email="operator@example.test"
            )
            operator_ai_analyses_status = client.get("/admin/ai-analyses").status_code
            report_hash = "a" * 64
            operator_run_report_status = client.get(f"/admin/run-reports/{report_hash}").status_code
            operator_run_report_json_status = client.get(
                f"/admin/run-reports/{report_hash}/report.json"
            ).status_code
            reviewer = Principal(
                user_id=REVIEWER_USER,
                membership_id=REVIEWER_MEMBERSHIP,
                workspace_id=WORKSPACE,
                roles=frozenset({Role.ANALYST_REVIEWER}),
                mfa_verified_at=None,
            )
            app.dependency_overrides[current_identity] = lambda: AuthIdentity(
                principal=reviewer, email="reviewer@example.test"
            )
            reviewer_ai_analyses_status = client.get("/admin/ai-analyses").status_code
            reviewer_run_report_status = client.get(f"/admin/run-reports/{report_hash}").status_code
            reviewer_run_report_json_status = client.get(
                f"/admin/run-reports/{report_hash}/report.json"
            ).status_code
    finally:
        import asyncio

        asyncio.run(engine.dispose())
    with _connect() as connection:
        connection.execute("SELECT set_config('app.workspace_id', %s, false)", (str(WORKSPACE),))
        try:
            connection.execute("SELECT count(*) FROM signal_outcome").fetchone()
            admin_direct_select_denied = False
        except psycopg.errors.InsufficientPrivilege:
            admin_direct_select_denied = True
        try:
            connection.execute("SELECT count(*) FROM telegram_signal_delivery").fetchone()
            admin_telegram_delivery_select_denied = False
        except psycopg.errors.InsufficientPrivilege:
            admin_telegram_delivery_select_denied = True
        try:
            connection.execute("DELETE FROM signal_outcome")
            delete_denied = False
        except psycopg.errors.InsufficientPrivilege:
            delete_denied = True
        telegram_write_privileges = connection.execute(
            "SELECT has_table_privilege(current_user, 'public.telegram_signal_delivery', "
            "'INSERT'), has_table_privilege(current_user, 'public.telegram_signal_delivery', "
            "'UPDATE'), has_table_privilege(current_user, 'public.telegram_signal_delivery', "
            "'DELETE')"
        ).fetchone()
        admin_telegram_delivery_dml_denied = not any(telegram_write_privileges)
    reader_role_denials: dict[str, bool] = {}
    with _admin_report_reader_connect() as reader:
        reader.execute("SELECT set_config('app.workspace_id', %s, false)", (str(WORKSPACE),))
        reader.execute("SELECT set_config('app.membership_id', %s, false)", (str(MEMBERSHIP),))
        owner_workspace_read_allowed = reader.execute(
            "SELECT public.wp06_admin_report_reader_can_read_workspace_page(%s)",
            (WORKSPACE,),
        ).fetchone()[0]
        for membership_id, role in (
            (FILTERED_MEMBERSHIP, "operator"),
            (REVIEWER_MEMBERSHIP, "analyst_reviewer"),
        ):
            reader.execute(
                "SELECT set_config('app.membership_id', %s, false)", (str(membership_id),)
            )
            reader_role_denials[role] = not reader.execute(
                "SELECT public.wp06_admin_report_reader_can_read_workspace_page(%s)",
                (WORKSPACE,),
            ).fetchone()[0]
    return {
        "status": [primary.status_code, gap.status_code, other.status_code],
        "primary_hit_rate": ">100.0%<" in primary.text,
        "primary_delivered": "Đã gửi" in primary.text,
        "primary_correct_badge": 'class="badge badge-success">Đúng' in primary.text,
        "gap_badge": "Thiếu nến" in gap.text,
        "filtered_empty": "khớp bộ lọc" in other.text,
        "admin_direct_select_denied": admin_direct_select_denied,
        "admin_telegram_delivery_select_denied": admin_telegram_delivery_select_denied,
        "admin_telegram_delivery_dml_denied": admin_telegram_delivery_dml_denied,
        "admin_delete_denied": delete_denied,
        "owner_ai_analyses_status": owner_ai_analyses_status,
        "operator_ai_analyses_status": operator_ai_analyses_status,
        "operator_run_report_status": operator_run_report_status,
        "operator_run_report_json_status": operator_run_report_json_status,
        "reviewer_ai_analyses_status": reviewer_ai_analyses_status,
        "reviewer_run_report_status": reviewer_run_report_status,
        "reviewer_run_report_json_status": reviewer_run_report_json_status,
        "reader_workspace_role_denials": reader_role_denials,
        "reader_workspace_owner_allowed": owner_workspace_read_allowed,
    }


with _connect() as connection:
    phase = os.environ["WP07M_PHASE"]
    if phase == "seed":
        result = _seed(connection)
    elif phase == "produce":
        # TestClient runs the actual app lifespan and independent producer task.
        result = _produce()
    elif phase == "prepare_filter_change":
        result = _prepare_filter_change()
    elif phase == "deliver":
        result = _deliver()
    elif phase == "throttle":
        result = _throttle()
    elif phase == "verify":
        result = _verify()
    elif phase == "outcome_seed":
        result = _outcome_seed(connection)
    elif phase == "outcome_score":
        result = _outcome_score()
    elif phase == "outcome_verify":
        result = _outcome_verify(connection)
    elif phase == "outcome_admin":
        result = _outcome_admin()
    else:
        raise AssertionError(phase)
    print(json.dumps(result, default=str))
