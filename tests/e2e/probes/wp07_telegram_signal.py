"""Probe WP-07B chạy dưới migrator và login signal-worker thật trong Compose."""

import json
import os
from pathlib import Path
from typing import Any, cast
from uuid import NAMESPACE_URL, UUID, uuid5

import psycopg

STATE = json.loads(os.environ["WP07_STATE"])
WORKSPACE = UUID(STATE["workspace_id"])
MEMBERSHIP = UUID(STATE["membership_id"])
BINDING = UUID(STATE["binding_id"])
SUBSCRIPTION = UUID(STATE["subscription_id"])
BOT = UUID(STATE["bot_id"])
ACCOUNT = UUID(STATE["account_id"])


def _id(name: str) -> UUID:
    return uuid5(NAMESPACE_URL, "crypidian-wp07-signal-e2e:" + name)


def _signal_targets(connection: psycopg.Connection[Any]) -> list[tuple[Any, ...]]:
    # Probe chạy autocommit, nên GUC phải có hiệu lực ở cấp session giữa hai câu lệnh.
    connection.execute(
        "SELECT set_config('app.workspace_id', %s, false), set_config('app.bot_id', %s, false)",
        (str(WORKSPACE), str(BOT)),
    )
    return cast(
        list[tuple[Any, ...]],
        connection.execute(
            "SELECT s.id, s.bot_id, s.telegram_chat_id, s.symbols, s.timeframes, "
            "s.directions, s.strategy_ids, s.setup_codes "
            "FROM telegram_signal_subscription s "
            "JOIN telegram_binding b ON b.workspace_id=s.workspace_id "
            "AND b.id=s.telegram_binding_id AND b.membership_id=s.membership_id "
            "JOIN user_membership m ON m.workspace_id=s.workspace_id "
            "AND m.id=s.membership_id "
            "WHERE s.workspace_id=%s AND s.enabled=true AND b.verified_at IS NOT NULL "
            "AND b.revoked_at IS NULL AND m.status='ACTIVE'",
            (WORKSPACE,),
        ).fetchall(),
    )


def _scalar(connection: psycopg.Connection[Any], query: str, params: tuple[Any, ...] = ()) -> Any:
    row = connection.execute(query, params).fetchone()
    assert row is not None
    return row[0]


password = Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]).read_text().strip()
with psycopg.connect(
    host="postgres",
    dbname="crypidian",
    user=os.environ["TRADING_BOT_DATABASE_USER"],
    password=password,
    autocommit=True,
) as connection:
    phase = os.environ["WP07_PHASE"]
    result: dict[str, Any]
    if phase == "seed":
        connection.execute(
            "INSERT INTO workspace (id, name, slug, mode, status) "
            "VALUES (%s, 'WP07 signal E2E', %s, 'PAPER', 'ACTIVE')",
            (WORKSPACE, "wp07-signal-" + WORKSPACE.hex[:12]),
        )
        user_id = _id("user")
        connection.execute(
            "INSERT INTO user_account (id, email_normalized, password_hash, status) "
            "VALUES (%s, %s, 'e2e-placeholder', 'ACTIVE')",
            (user_id, f"wp07-{WORKSPACE.hex[:12]}@example.invalid"),
        )
        connection.execute(
            "INSERT INTO user_membership (id, workspace_id, user_id, status) "
            "VALUES (%s, %s, %s, 'ACTIVE')",
            (MEMBERSHIP, WORKSPACE, user_id),
        )
        connection.execute(
            "INSERT INTO trading_account (id, workspace_id, name, venue, mode, environment, "
            "status, max_notional) VALUES (%s, %s, 'signal-e2e', 'binance_usdm', 'PAPER', "
            "'local', 'ENABLED', 1000)",
            (ACCOUNT, WORKSPACE),
        )
        bot_row = connection.execute(
            "SELECT id FROM bot_instance WHERE workspace_id=%s AND trading_account_id=%s",
            (WORKSPACE, ACCOUNT),
        ).fetchone()
        assert bot_row is not None
        bot_id = bot_row[0]
        connection.execute(
            "INSERT INTO telegram_binding (id, workspace_id, membership_id, telegram_user_id, "
            "verified_at, revoked_at) VALUES (%s, %s, %s, '987654321', now(), NULL)",
            (BINDING, WORKSPACE, MEMBERSHIP),
        )
        connection.execute(
            "INSERT INTO telegram_signal_subscription (id, workspace_id, membership_id, bot_id, "
            "telegram_binding_id, telegram_chat_id, enabled, symbols, timeframes, directions, "
            "strategy_ids, setup_codes) "
            "VALUES (%s, %s, %s, %s, %s, 987654321, true, '[\"BTCUSDT\"]'::jsonb, "
            "'[\"1h\"]'::jsonb, '[\"LONG\"]'::jsonb, '[\"H01\"]'::jsonb, "
            "'[\"H01_BREAKOUT\"]'::jsonb)",
            (SUBSCRIPTION, WORKSPACE, MEMBERSHIP, bot_id, BINDING),
        )
        result = {"seeded": True, "bot_id": str(bot_id)}
    elif phase == "worker_active_binding":
        targets = _signal_targets(connection)
        assert targets == [
            (SUBSCRIPTION, BOT, 987654321, ["BTCUSDT"], ["1h"], ["LONG"], ["H01"], ["H01_BREAKOUT"])
        ], targets
        assert _scalar(connection, "SELECT current_user = 'crypidian_signal_worker'")
        assert not _scalar(
            connection,
            "SELECT has_table_privilege(current_user, %s, %s)",
            ("order_intent", "INSERT"),
        )
        result = {"active_targets": len(targets), "order_insert": False}
    elif phase == "admin_set_topics":
        # TG-4: admin-web thật (role crypidian_admin_web) lưu topic qua store của ứng dụng.
        import asyncio

        from trading_bot.adapters.database.engine import (
            create_database_engine,
            create_session_factory,
            database_url_from_secret,
        )
        from trading_bot.telegram.webhook import DatabaseTelegramStore

        async def _admin_topics() -> dict[str, Any]:
            engine = create_database_engine(
                database_url_from_secret(
                    username=os.environ["TRADING_BOT_DATABASE_USER"],
                    password_file=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]),
                    host="postgres",
                    database="crypidian",
                )
            )
            try:
                store = DatabaseTelegramStore(create_session_factory(engine))
                chat = await store.binding_chat(WORKSPACE, MEMBERSHIP)
                saved = await store.set_topics(
                    WORKSPACE, MEMBERSHIP, MEMBERSHIP, signal_thread_id=55, report_thread_id=66
                )
                listed = await store.list_bindings(WORKSPACE)
                return {"chat": chat, "saved": saved, "topics": [b["topics"] for b in listed]}
            finally:
                await engine.dispose()

        result = asyncio.run(_admin_topics())
        assert _scalar(connection, "SELECT current_user = 'crypidian_admin_web'")
        assert not _scalar(
            connection,
            "SELECT has_column_privilege(current_user, 'telegram_binding', "
            "'telegram_user_id', 'UPDATE')",
        )
        try:
            connection.execute(
                "SELECT set_config('app.workspace_id', %s, false)", (str(WORKSPACE),)
            )
            connection.execute(
                "UPDATE telegram_binding SET report_thread_id=0 WHERE workspace_id=%s AND id=%s",
                (WORKSPACE, BINDING),
            )
        except psycopg.errors.CheckViolation:
            result["zero_thread_rejected"] = True
    elif phase == "worker_topic_routing":
        # TG-4: repository + worker-side routing thật dưới role signal-worker.
        import asyncio

        from trading_bot.adapters.database.engine import (
            create_database_engine,
            create_session_factory,
            database_url_from_secret,
        )
        from trading_bot.adapters.database.repositories.telegram_signals import (
            TelegramSignalRepository,
        )
        from trading_bot.adapters.telegram.recording_sender import RecordingTelegramSender
        from trading_bot.adapters.telegram.topic_sender import bind_topic
        from trading_bot.application.outbox import UnitOfWork

        async def _routing() -> dict[str, Any]:
            engine = create_database_engine(
                database_url_from_secret(
                    username=os.environ["TRADING_BOT_DATABASE_USER"],
                    password_file=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]),
                    host="postgres",
                    database="crypidian",
                )
            )
            try:
                async with UnitOfWork(
                    create_session_factory(engine), workspace_id=WORKSPACE, bot_id=BOT
                ) as uow:
                    targets = await TelegramSignalRepository(
                        uow.session
                    ).list_enabled_subscriptions(workspace_id=WORKSPACE)
            finally:
                await engine.dispose()
            sender = RecordingTelegramSender()
            for target in targets:
                await bind_topic(sender, target.report_thread_id).send_message(
                    target.chat_id, "PAPER report"
                )
            return {"threads": [list(item) for item in sender.threads]}

        result = asyncio.run(_routing())
        connection.execute(
            "SELECT set_config('app.workspace_id', %s, false), set_config('app.bot_id', %s, false)",
            (str(WORKSPACE), str(BOT)),
        )
        result["signal_thread"] = _scalar(
            connection,
            "SELECT b.signal_thread_id FROM telegram_binding b WHERE b.workspace_id=%s AND b.id=%s",
            (WORKSPACE, BINDING),
        )
        for column in ("signal_thread_id", "report_thread_id"):
            assert not _scalar(
                connection,
                "SELECT has_column_privilege(current_user, 'telegram_binding', %s, 'UPDATE')",
                (column,),
            ), column
    elif phase == "revoke_binding":
        connection.execute(
            "UPDATE telegram_binding SET revoked_at=now() WHERE workspace_id=%s AND id=%s",
            (WORKSPACE, BINDING),
        )
        result = {"revoked": True}
    elif phase == "worker_revoked_binding":
        targets = _signal_targets(connection)
        assert targets == [], targets
        result = {"active_targets": 0, "revoked_binding_blocked": True}
    elif phase == "deactivate_member":
        connection.execute(
            "UPDATE telegram_binding SET revoked_at=NULL WHERE workspace_id=%s AND id=%s",
            (WORKSPACE, BINDING),
        )
        connection.execute(
            "UPDATE user_membership SET status='SUSPENDED' WHERE workspace_id=%s AND id=%s",
            (WORKSPACE, MEMBERSHIP),
        )
        result = {"membership_disabled": True}
    elif phase == "worker_inactive_member":
        targets = _signal_targets(connection)
        assert targets == [], targets
        result = {"active_targets": 0, "inactive_membership_blocked": True}
    elif phase == "acl":
        assert _scalar(
            connection,
            "SELECT has_column_privilege(current_user, 'telegram_signal_subscription', "
            "'telegram_chat_id', 'SELECT')",
        )
        assert _scalar(
            connection,
            "SELECT has_column_privilege(current_user, 'telegram_signal_delivery', "
            "'status', 'UPDATE')",
        )
        assert _scalar(
            connection,
            "SELECT has_column_privilege(current_user, 'bot_decision', 'payload', 'SELECT')",
        )
        assert _scalar(
            connection,
            "SELECT has_column_privilege(current_user, 'feature_snapshot', 'timeframe', 'SELECT')",
        )
        for column in ("symbols", "timeframes", "directions", "strategy_ids", "setup_codes"):
            assert _scalar(
                connection,
                "SELECT has_column_privilege('crypidian_signal_worker', "
                "'telegram_signal_subscription', %s, 'SELECT')",
                (column,),
            ), column
            assert _scalar(
                connection,
                "SELECT has_column_privilege('crypidian_admin_web', "
                "'telegram_signal_subscription', %s, 'UPDATE')",
                (column,),
            ), column
        assert _scalar(
            connection,
            "SELECT EXISTS (SELECT 1 FROM pg_constraint "
            "WHERE conrelid='telegram_signal_delivery'::regclass AND contype='c' "
            "AND position('FILTERED' in pg_get_constraintdef(oid)) > 0)",
        )
        # TG-2: delivery bị chống spam ghi SUPPRESSED (migration c3e5a7b9d1f4).
        assert _scalar(
            connection,
            "SELECT EXISTS (SELECT 1 FROM pg_constraint "
            "WHERE conrelid='telegram_signal_delivery'::regclass AND contype='c' "
            "AND position('SUPPRESSED' in pg_get_constraintdef(oid)) > 0)",
        )
        role_state = connection.execute(
            "SELECT rolcanlogin, rolsuper, rolbypassrls, rolinherit, "
            "pg_has_role(current_user, 'crypidian_app', 'MEMBER') "
            "FROM pg_roles WHERE rolname=current_user"
        ).fetchone()
        assert role_state == (True, False, False, False, False), role_state
        # CRY-274 (migration a3c7e9f1b5d2): signal-worker ĐƯỢC đọc cột telegram_user_id
        # (private chat id) để gửi cảnh báo vận hành tới mọi binding còn hiệu lực của
        # workspace — mở rộng có chủ đích, giới hạn cột + RLS workspace; vẫn cấm ghi binding.
        assert _scalar(
            connection,
            "SELECT has_column_privilege(current_user, 'telegram_binding', "
            "'telegram_user_id', 'SELECT')",
        )
        for privilege in ("INSERT", "UPDATE", "DELETE"):
            assert not _scalar(
                connection,
                "SELECT has_table_privilege(current_user, 'telegram_binding', %s)",
                (privilege,),
            ), privilege
        for table in (
            "order_intent",
            "fill",
            "trade",
            "trade_cost",
            "position_event",
            "risk_reservation",
            "venue_order_intent",
            "exchange_order",
        ):
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert not _scalar(
                    connection,
                    "SELECT has_table_privilege(current_user, %s, %s)",
                    (table, privilege),
                ), (table, privilege)
        # TG-3 (migration d5f7b9c1e3a6): chỉ SELECT theo cột ledger PAPER cần cho tin kết quả,
        # ghi delivery ledger riêng; không có quyền mức bảng hay quyền ghi ledger nào.
        for table, column in (
            ("trade", "net_pnl"),
            ("fill", "price"),
            ("position_event", "payload"),
            ("risk_reservation", "reserved_risk"),
            ("bot_instance", "name"),
            ("telegram_trade_notification", "status"),
        ):
            assert _scalar(
                connection,
                "SELECT has_column_privilege(current_user, %s, %s, 'SELECT')",
                (table, column),
            ), (table, column)
        for table, column in (
            ("trade", "lineage"),
            ("trade", "gross_pnl"),
            ("fill", "lineage"),
            ("risk_reservation", "reserved_notional"),
        ):
            assert not _scalar(
                connection,
                "SELECT has_column_privilege(current_user, %s, %s, 'SELECT')",
                (table, column),
            ), (table, column)
        for table in ("trade", "fill", "position_event", "risk_reservation", "bot_instance"):
            for privilege in ("INSERT", "UPDATE"):
                assert not _scalar(
                    connection,
                    "SELECT has_any_column_privilege(current_user, %s, %s)",
                    (table, privilege),
                ), (table, privilege)
        for table in ("telegram_trade_notification", "telegram_paper_report_delivery"):
            assert _scalar(
                connection,
                "SELECT has_column_privilege(current_user, %s, 'status', 'UPDATE')",
                (table,),
            ), table
            assert not _scalar(
                connection, "SELECT has_table_privilege(current_user, %s, 'DELETE')", (table,)
            ), table
        # WP-07B lifecycle notifications & signal_outcome column-only read grants
        assert _scalar(
            connection,
            "SELECT has_column_privilege(current_user, "
            "'telegram_signal_lifecycle_notification', 'status', 'UPDATE')",
        )
        assert _scalar(
            connection,
            "SELECT has_table_privilege(current_user, "
            "'telegram_signal_lifecycle_notification', 'SELECT')",
        )
        assert _scalar(
            connection,
            "SELECT has_table_privilege(current_user, "
            "'telegram_signal_lifecycle_notification', 'INSERT')",
        )
        assert not _scalar(
            connection,
            "SELECT has_table_privilege(current_user, "
            "'telegram_signal_lifecycle_notification', 'DELETE')",
        )
        for col in ("decision_id", "invalidated", "status", "scored_at"):
            assert _scalar(
                connection,
                "SELECT has_column_privilege(current_user, 'signal_outcome', %s, 'SELECT')",
                (col,),
            ), col
        assert not _scalar(
            connection, "SELECT has_table_privilege(current_user, 'signal_outcome', 'SELECT')"
        )
        assert not _scalar(
            connection, "SELECT has_table_privilege(current_user, 'signal_outcome', 'DELETE')"
        )
        for priv in ("INSERT", "UPDATE"):
            assert not _scalar(
                connection,
                "SELECT has_any_column_privilege(current_user, 'signal_outcome', %s)",
                (priv,),
            ), priv
        result = {"signal_scope_grants": True, "order_privileges": False}
    elif phase == "admin_set_delivery_policy":
        import asyncio
        from datetime import timedelta

        from trading_bot.adapters.database.engine import (
            create_database_engine,
            create_session_factory,
            database_url_from_secret,
        )
        from trading_bot.adapters.database.repositories.telegram_signals import (
            TelegramSignalRepository,
        )
        from trading_bot.application.outbox import UnitOfWork
        from trading_bot.application.telegram_signals import TelegramDeliveryPolicy

        async def _set_policy() -> dict[str, Any]:
            engine = create_database_engine(
                database_url_from_secret(
                    username=os.environ["TRADING_BOT_DATABASE_USER"],
                    password_file=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]),
                    host="postgres",
                    database="crypidian",
                )
            )
            policy = TelegramDeliveryPolicy(
                cooldown=timedelta(minutes=45),
                max_per_hour=4,
                max_per_day=12,
                quiet_hours_start="23:00",
                quiet_hours_end="07:00",
                timezone_name="Asia/Ho_Chi_Minh",
                notification_types=("CANDIDATE", "PAPER_TRADE_CLOSED"),
            )
            try:
                async with UnitOfWork(
                    create_session_factory(engine),
                    workspace_id=WORKSPACE,
                    bot_id=BOT,
                    actor_membership_id=MEMBERSHIP,
                ) as uow:
                    repo = TelegramSignalRepository(uow.session)
                    binding = await repo.active_binding(
                        workspace_id=WORKSPACE, membership_id=MEMBERSHIP
                    )
                    assert binding is not None
                    row = await repo.put_subscription(
                        workspace_id=WORKSPACE,
                        membership_id=MEMBERSHIP,
                        bot_id=BOT,
                        binding=binding,
                        enabled=True,
                        delivery_policy=policy,
                    )
                    return {"saved": True, "policy": row.delivery_policy}
            finally:
                await engine.dispose()

        assert _scalar(connection, "SELECT current_user = 'crypidian_admin_web'")
        result = asyncio.run(_set_policy())
    elif phase == "worker_delivery_policy":
        import asyncio
        from datetime import UTC, datetime, timedelta

        from trading_bot.adapters.database.engine import (
            create_database_engine,
            create_session_factory,
            database_url_from_secret,
        )
        from trading_bot.adapters.database.repositories.telegram_signals import (
            TelegramSignalRepository,
        )
        from trading_bot.adapters.database.repositories.telegram_trade_results import (
            TelegramTradeResultRepository,
        )
        from trading_bot.application.outbox import UnitOfWork
        from trading_bot.application.telegram_trade_results import TradeNotificationKind

        assert _scalar(connection, "SELECT current_user = 'crypidian_signal_worker'")
        assert _scalar(
            connection,
            "SELECT has_column_privilege(current_user, 'telegram_signal_subscription', "
            "'delivery_policy', 'SELECT')",
        )
        assert not _scalar(
            connection,
            "SELECT has_column_privilege(current_user, 'telegram_signal_subscription', "
            "'delivery_policy', 'UPDATE')",
        )

        async def _check_worker_policy() -> dict[str, Any]:
            engine = create_database_engine(
                database_url_from_secret(
                    username=os.environ["TRADING_BOT_DATABASE_USER"],
                    password_file=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]),
                    host="postgres",
                    database="crypidian",
                )
            )
            t0 = datetime(2026, 11, 18, 8, 0, tzinfo=UTC)
            t_quiet = datetime(2026, 11, 18, 16, 30, tzinfo=UTC)
            try:
                sessions = create_session_factory(engine)
                async with UnitOfWork(sessions, workspace_id=WORKSPACE) as uow:
                    targets = await TelegramSignalRepository(
                        uow.session
                    ).list_enabled_subscriptions(workspace_id=WORKSPACE)
                assert len(targets) == 1
                policy = targets[0].delivery_policy
                async with UnitOfWork(sessions, workspace_id=WORKSPACE, bot_id=BOT) as uow:
                    trade_repo = TelegramTradeResultRepository(uow.session)
                    await trade_repo.enqueue_trade_notification(
                        workspace_id=WORKSPACE,
                        bot_id=BOT,
                        subscription_id=SUBSCRIPTION,
                        trade_id=_id("policy-open"),
                        kind=TradeNotificationKind.OPENED,
                        available_at=t0,
                    )
                    await trade_repo.enqueue_trade_notification(
                        workspace_id=WORKSPACE,
                        bot_id=BOT,
                        subscription_id=SUBSCRIPTION,
                        trade_id=_id("policy-close"),
                        kind=TradeNotificationKind.CLOSED,
                        available_at=t0 + timedelta(seconds=1),
                    )
                async with UnitOfWork(sessions, workspace_id=WORKSPACE, bot_id=BOT) as uow:
                    open_claim = await TelegramTradeResultRepository(
                        uow.session
                    ).claim_trade_notification(
                        workspace_id=WORKSPACE,
                        bot_id=BOT,
                        worker_id="wp07-policy-probe",
                        now=t0 + timedelta(seconds=2),
                        lease_duration=timedelta(seconds=30),
                        max_attempts=5,
                    )
                async with UnitOfWork(sessions, workspace_id=WORKSPACE, bot_id=BOT) as uow:
                    close_claim = await TelegramTradeResultRepository(
                        uow.session
                    ).claim_trade_notification(
                        workspace_id=WORKSPACE,
                        bot_id=BOT,
                        worker_id="wp07-policy-probe",
                        now=t_quiet,
                        lease_duration=timedelta(seconds=30),
                        max_attempts=5,
                    )
                assert open_claim is not None
                assert close_claim is not None
                return {
                    "quiet_hours_start": policy.quiet_hours_start,
                    "open_filtered": open_claim.filtered,
                    "open_reason": open_claim.suppressed_reason,
                    "close_filtered": close_claim.filtered,
                    "close_reason": close_claim.suppressed_reason,
                }
            finally:
                await engine.dispose()

        result = asyncio.run(_check_worker_policy())
    elif phase == "setup_chat_cap_and_lifecycle":
        from datetime import UTC, datetime, timedelta

        from psycopg.types.json import Jsonb

        from trading_bot.application.bot_dispatcher import (
            BOT_DECISION_NAMESPACE,
            BotDecision,
            BotDecisionStatus,
            _canonical_json,
            _decision_payload,
            _hash,
        )

        t0 = datetime(2026, 11, 30, 8, 0, tzinfo=UTC)
        account2 = _id("account2")
        sub2 = _id("subscription2")
        set_id = _id("settings-v1")
        snap_id = _id("snap-1")
        snap_hash = "f" * 64
        set_hash = "a" * 64
        cfg1 = _id("cfg-bot1")
        cfg2 = _id("cfg-bot2")

        policy_all = {
            "cooldown_minutes": 0,
            "max_per_hour": 6,
            "max_per_day": 24,
            "quiet_hours_start": None,
            "quiet_hours_end": None,
            "timezone_name": "Asia/Ho_Chi_Minh",
            "notification_types": ["CANDIDATE", "INVALIDATION", "EXPIRY"],
        }
        connection.execute(
            "UPDATE telegram_signal_subscription SET "
            "symbols='[]'::jsonb, timeframes='[]'::jsonb, directions='[]'::jsonb, "
            "strategy_ids='[]'::jsonb, setup_codes='[]'::jsonb, delivery_policy=%s "
            "WHERE workspace_id=%s AND id=%s",
            (Jsonb(policy_all), WORKSPACE, SUBSCRIPTION),
        )
        connection.execute(
            "INSERT INTO trading_account (id, workspace_id, name, venue, mode, environment, "
            "status, max_notional) VALUES (%s, %s, 'signal-e2e-2', 'binance_usdm', 'PAPER', "
            "'local', 'ENABLED', 1000)",
            (account2, WORKSPACE),
        )
        bot2 = _scalar(
            connection,
            "SELECT id FROM bot_instance WHERE workspace_id=%s AND trading_account_id=%s",
            (WORKSPACE, account2),
        )
        connection.execute(
            "INSERT INTO telegram_signal_subscription (id, workspace_id, membership_id, bot_id, "
            "telegram_binding_id, telegram_chat_id, enabled, symbols, timeframes, directions, "
            "strategy_ids, setup_codes, delivery_policy) "
            "VALUES (%s, %s, %s, %s, %s, 987654321, true, '[]'::jsonb, '[]'::jsonb, '[]'::jsonb, "
            "'[]'::jsonb, '[]'::jsonb, %s)",
            (sub2, WORKSPACE, MEMBERSHIP, bot2, BINDING, Jsonb(policy_all)),
        )
        connection.execute(
            "INSERT INTO workspace_settings_version (id, workspace_id, version, schema_version, "
            "settings_json, settings_hash, status, created_by) "
            "VALUES (%s, %s, 1, 1, '{}'::jsonb, %s, 'PUBLISHED', %s)",
            (set_id, WORKSPACE, set_hash, MEMBERSHIP),
        )
        connection.execute(
            "INSERT INTO feature_snapshot (id, workspace_id, snapshot_id, content_hash, symbol, "
            "timeframe, as_of, computed_at, schema_hash, formula_hash, code_hash, input_bar_ids, "
            "input_event_ids, features, warmup, quality_flags, data_freshness, data_coverage, "
            "regime, is_usable, canonical_json) VALUES "
            "(%s, %s, %s, %s, 'BTCUSDT', '1h', %s, %s, %s, %s, %s, '[]'::jsonb, '[]'::jsonb, "
            "'{}'::jsonb, '{}'::jsonb, '[]'::jsonb, 'FRESH', 1.0, '{}'::jsonb, true, '{}')",
            (snap_id, WORKSPACE, snap_hash, snap_hash, t0, t0, "e" * 64, "d" * 64, "c" * 64),
        )
        for cfg_id, b_id, a_id in ((cfg1, BOT, ACCOUNT), (cfg2, bot2, account2)):
            connection.execute(
                "INSERT INTO bot_config_version (id, workspace_id, bot_id, account_id, version, "
                "revision, schema_version, base_settings_version_id, base_settings_hash, "
                "overlay_json, overlay_hash, status, created_by, updated_by) VALUES "
                "(%s, %s, %s, %s, 1, 1, 1, %s, %s, '{}'::jsonb, %s, 'DRAFT', %s, %s)",
                (cfg_id, WORKSPACE, b_id, a_id, set_id, set_hash, "1" * 64, MEMBERSHIP, MEMBERSHIP),
            )
            connection.execute(
                "UPDATE bot_config_version SET status='PUBLISHED', approved_by=%s, "
                "published_at=%s, effective_at=%s WHERE id=%s",
                (MEMBERSHIP, t0, t0, cfg_id),
            )

        def _insert_cand(
            idx: int,
            b_id: UUID,
            a_id: UUID,
            cfg_id: UUID,
            symbol: str,
            sig_at: datetime,
            exp_at: datetime,
        ) -> UUID:
            ev_id = _id(f"ev-{idx}")
            ev_hash = f"wp07ev{idx:058d}"
            job_id = _id(f"job-{idx}")
            idem_key = f"wp07id{idx:058d}"
            dec_id = uuid5(BOT_DECISION_NAMESPACE, "decision:" + idem_key)
            cand_id = f"wp07ca{idx:058d}"
            connection.execute(
                "INSERT INTO shared_signal_evidence (id, workspace_id, symbol, setup_type, "
                "observed_at, available_at, validity_end, feature_snapshot_id, source_refs, "
                "content_hash, evidence_hash, schema_version, canonical_json) VALUES "
                "(%s, %s, %s, 'H01_ENTRY', %s, %s, %s, %s, %s, %s, %s, 'v1', '{}')",
                (
                    ev_id,
                    WORKSPACE,
                    symbol,
                    sig_at,
                    sig_at,
                    exp_at,
                    snap_hash,
                    Jsonb([f"bar-{idx}"]),
                    ev_hash,
                    ev_hash,
                ),
            )
            connection.execute(
                "INSERT INTO bot_decision_job (id, workspace_id, bot_id, account_id, "
                "evidence_id, evidence_hash, bot_config_version_id, evaluated_at, "
                "context_hash, context_payload, status, completed_at, attempts) VALUES "
                "(%s, %s, %s, %s, %s, %s, %s, %s, %s, '{}'::jsonb, 'COMPLETED', %s, 1)",
                (
                    job_id,
                    WORKSPACE,
                    b_id,
                    a_id,
                    ev_id,
                    ev_hash,
                    cfg_id,
                    sig_at,
                    f"{idx:064d}",
                    sig_at,
                ),
            )
            cand_obj = {
                "candidate_id": cand_id,
                "symbol": symbol,
                "direction": "LONG",
                "timeframe": "1h",
                "strategy_id": "H01",
                "strategy_release_id": "h01-v1",
                "reference_price": "50000",
                "signal_at": sig_at.isoformat(),
                "expires_at": exp_at.isoformat(),
                "reason_code": "H01_ENTRY",
                "detail_vi": f"WP07B case {idx}",
            }
            payload = _decision_payload(
                {
                    "decision_id": dec_id,
                    "job_id": job_id,
                    "workspace_id": WORKSPACE,
                    "bot_id": b_id,
                    "account_id": a_id,
                    "evidence_id": ev_id,
                    "evidence_hash": ev_hash,
                    "feature_snapshot_id": snap_hash,
                    "bot_config_version_id": cfg_id,
                    "bot_config_hash": "1" * 64,
                    "root_settings_version_id": set_id,
                    "root_settings_hash": set_hash,
                    "strategy_release_id": "h01-v1",
                    "strategy_release_hash": "2" * 64,
                    "strategy_parameters": (),
                    "model_release_id": None,
                    "evaluated_at": sig_at,
                    "status": BotDecisionStatus.CANDIDATE,
                    "reason_code": "H01_ENTRY",
                    "detail_vi": f"WP07B case {idx}",
                    "decision_snapshot_id": "3" * 64,
                    "candidate_json": _canonical_json(cand_obj),
                    "gate_details": (),
                    "idempotency_key": idem_key,
                    "checklist_json": None,
                }
            )
            dec_hash = _hash(payload)
            BotDecision.from_payload(payload, dec_hash)
            connection.execute(
                "INSERT INTO bot_decision (id, workspace_id, bot_id, account_id, job_id, "
                "evidence_id, evidence_hash, bot_config_version_id, bot_config_hash, "
                "root_settings_version_id, root_settings_hash, strategy_release_id, evaluated_at, "
                "status, candidate_id, reason_code, idempotency_key, decision_hash, payload, "
                "created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'h01-v1', %s, 'CANDIDATE', "
                "%s, 'H01_ENTRY', %s, %s, %s, %s)",
                (
                    dec_id,
                    WORKSPACE,
                    b_id,
                    a_id,
                    job_id,
                    ev_id,
                    ev_hash,
                    cfg_id,
                    "1" * 64,
                    set_id,
                    set_hash,
                    sig_at,
                    cand_id,
                    idem_key,
                    dec_hash,
                    Jsonb(payload),
                    sig_at,
                ),
            )
            return dec_id

        dec_a = _insert_cand(1, BOT, ACCOUNT, cfg1, "BTCUSDT", t0, t0 + timedelta(minutes=40))
        dec_b = _insert_cand(
            2,
            bot2,
            account2,
            cfg2,
            "ETHUSDT",
            t0 + timedelta(seconds=1),
            t0 + timedelta(minutes=40),
        )
        dec_exp = _insert_cand(
            3, BOT, ACCOUNT, cfg1, "SOLUSDT", t0 + timedelta(seconds=2), t0 + timedelta(minutes=30)
        )
        result = {
            "setup_done": True,
            "bot2": str(bot2),
            "sub2": str(sub2),
            "dec_a": str(dec_a),
            "dec_b": str(dec_b),
            "dec_exp": str(dec_exp),
        }
    elif phase == "worker_chat_cap_phase1":
        import asyncio
        from datetime import UTC, datetime, timedelta

        from trading_bot.adapters.database.engine import (
            create_database_engine,
            create_session_factory,
            database_url_from_secret,
        )
        from trading_bot.adapters.telegram.recording_sender import RecordingTelegramSender
        from trading_bot.application.telegram_signals import (
            ChatRateCapPolicy,
            SignalThrottlePolicy,
        )
        from trading_bot.workers.telegram_signal_worker import TelegramSignalDeliveryWorker

        assert _scalar(connection, "SELECT current_user = 'crypidian_signal_worker'")
        t0 = datetime(2026, 11, 30, 8, 0, tzinfo=UTC)
        bot2 = UUID(STATE["bot2"])

        async def _no_sleep() -> None:
            return None

        async def _run() -> dict[str, Any]:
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
                session_factory=create_session_factory(engine),
                workspace_id=WORKSPACE,
                sender=sender,
                worker_id="wp07b-chatcap-e2e",
                throttle=SignalThrottlePolicy(cooldown=timedelta(0), max_per_hour=6),
                chat_rate_cap=ChatRateCapPolicy(max_per_hour=1, max_per_day=10),
                now=lambda: t0 + timedelta(seconds=10),
                sleep=lambda _s: _no_sleep(),
            )
            try:
                sent = await worker.tick()
                return {"sent": sent, "messages": len(sender.messages)}
            finally:
                await engine.dispose()

        out = asyncio.run(_run())
        rows_by_bot: dict[str, list[tuple[str, str | None]]] = {}
        for key, b_id in (("bot1", BOT), ("bot2", bot2)):
            connection.execute(
                "SELECT set_config('app.workspace_id', %s, false), "
                "set_config('app.bot_id', %s, false)",
                (str(WORKSPACE), str(b_id)),
            )
            rows_by_bot[key] = [
                (str(r[0]), None if r[1] is None else str(r[1]))
                for r in connection.execute(
                    "SELECT status, last_error_code FROM telegram_signal_delivery "
                    "WHERE workspace_id=%s AND bot_id=%s ORDER BY created_at",
                    (WORKSPACE, b_id),
                ).fetchall()
            ]
        all_rows = rows_by_bot["bot1"] + rows_by_bot["bot2"]
        sent_statuses = [r for r in all_rows if r[0] == "SENT"]
        suppressed_cap = [
            r for r in all_rows if r[0] == "SUPPRESSED" and r[1] == "SIGNAL_CHAT_HOURLY_CAP"
        ]
        sent_bots = [k for k, rlist in rows_by_bot.items() if any(r[0] == "SENT" for r in rlist)]
        other_bot = "bot2" if sent_bots == ["bot1"] else "bot1"
        assert len(sent_statuses) == 1, all_rows
        assert len(sent_bots) == 1, rows_by_bot
        assert ("SUPPRESSED", "SIGNAL_CHAT_HOURLY_CAP") in rows_by_bot[other_bot], rows_by_bot
        assert len(suppressed_cap) >= 1, all_rows
        out["sent_count"] = len(sent_statuses)
        out["chat_cap_suppressed"] = len(suppressed_cap)
        result = out
    elif phase == "seed_lifecycle_triggers":
        from datetime import UTC, datetime, timedelta

        from psycopg.types.json import Jsonb

        t0 = datetime(2026, 11, 30, 8, 0, tzinfo=UTC)
        dec_a = UUID(STATE["dec_a"])
        dec_exp = UUID(STATE["dec_exp"])
        dec_b = UUID(STATE["dec_b"])
        bot2 = UUID(STATE["bot2"])
        sub2 = UUID(STATE["sub2"])

        # Seed signal_outcome invalidated=True cho một decision đã SENT (từ bot1 hoặc bot2)
        sent_row = connection.execute(
            "SELECT d.id, d.bot_id, d.decision_id FROM telegram_signal_delivery d "
            "WHERE d.workspace_id=%s AND d.status='SENT' LIMIT 1",
            (WORKSPACE,),
        ).fetchone()
        assert sent_row is not None
        sent_dec_id = sent_row[2]
        sent_bot_id = sent_row[1]
        # Đảm bảo dec_exp khác với sent_dec_id là SENT để kiểm EXPIRY ở bước sau
        other_dec = dec_exp if sent_dec_id != dec_exp else dec_a
        connection.execute(
            "INSERT INTO telegram_signal_delivery (id, workspace_id, bot_id, subscription_id, "
            "decision_id, status, attempts, available_at, sent_at) VALUES "
            "(%s, %s, %s, %s, %s, 'SENT', 1, %s, %s) "
            "ON CONFLICT ON CONSTRAINT uq_telegram_signal_delivery_decision "
            "DO UPDATE SET status='SENT', sent_at=%s, last_error_code=NULL",
            (
                _id("del-exp-seed"),
                WORKSPACE,
                BOT,
                SUBSCRIPTION,
                other_dec,
                t0 + timedelta(seconds=2),
                t0 + timedelta(seconds=3),
                t0 + timedelta(seconds=3),
            ),
        )
        connection.execute(
            "INSERT INTO signal_outcome (id, workspace_id, bot_id, decision_id, method_version, "
            "label_version, horizon_bars, status, symbol, timeframe, direction, strategy_id, "
            "strategy_release_id, signal_at, first_touch, invalidated, outcome_r, label, "
            "bar_sources, input_hash, scored_at) VALUES "
            "(%s, %s, %s, %s, 'sig-outcome-v2', 'signal-gross-r-band-v1', 4, 'SCORED', "
            "'BTCUSDT', '1h', 'long', 'H01', 'h01-v1', %s, 'SL', true, -1.0, -1, '[]'::jsonb, "
            "%s, %s)",
            (
                _id("out-inv"),
                WORKSPACE,
                sent_bot_id,
                sent_dec_id,
                t0,
                "a" * 64,
                t0 + timedelta(minutes=10),
            ),
        )
        # Tắt EXPIRY cho SUBSCRIPTION_2 và chèn 1 EXPIRY row để test FILTERED
        policy_no_exp = {
            "cooldown_minutes": 0,
            "max_per_hour": 6,
            "max_per_day": 24,
            "quiet_hours_start": None,
            "quiet_hours_end": None,
            "timezone_name": "Asia/Ho_Chi_Minh",
            "notification_types": ["CANDIDATE", "INVALIDATION"],
        }
        connection.execute(
            "UPDATE telegram_signal_subscription SET delivery_policy=%s WHERE id=%s",
            (Jsonb(policy_no_exp), sub2),
        )
        connection.execute(
            "INSERT INTO telegram_signal_lifecycle_notification (id, workspace_id, bot_id, "
            "subscription_id, decision_id, event_kind, reason_code, detail_vi, status, attempts, "
            "available_at, created_at) VALUES (%s, %s, %s, %s, %s, 'EXPIRY', "
            "'SIGNAL_EXPIRED_AFTER_SENT', 'Sub tắt EXPIRY', 'PENDING', 0, %s, %s)",
            (
                _id("lc-filtered"),
                WORKSPACE,
                bot2,
                sub2,
                dec_b,
                t0 + timedelta(minutes=10),
                t0 + timedelta(minutes=10),
            ),
        )
        result = {"inv_decision": str(sent_dec_id), "exp_decision": str(other_dec)}
    elif phase == "worker_chat_cap_phase2":
        import asyncio
        from datetime import UTC, datetime, timedelta

        from trading_bot.adapters.database.engine import (
            create_database_engine,
            create_session_factory,
            database_url_from_secret,
        )
        from trading_bot.adapters.telegram.recording_sender import RecordingTelegramSender
        from trading_bot.application.telegram_signals import (
            ChatRateCapPolicy,
            SignalThrottlePolicy,
        )
        from trading_bot.workers.telegram_signal_worker import TelegramSignalDeliveryWorker

        assert _scalar(connection, "SELECT current_user = 'crypidian_signal_worker'")
        t0 = datetime(2026, 11, 30, 8, 0, tzinfo=UTC)
        clock = {"now": t0 + timedelta(minutes=12)}
        bot2 = UUID(STATE["bot2"])
        inv_dec = UUID(STATE["inv_decision"])
        exp_dec = UUID(STATE["exp_decision"])

        async def _no_sleep() -> None:
            return None

        async def _run() -> dict[str, Any]:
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
                session_factory=create_session_factory(engine),
                workspace_id=WORKSPACE,
                sender=sender,
                worker_id="wp07b-lifecycle-e2e",
                throttle=SignalThrottlePolicy(cooldown=timedelta(0), max_per_hour=20),
                chat_rate_cap=ChatRateCapPolicy(max_per_hour=20, max_per_day=50),
                now=lambda: clock["now"],
                sleep=lambda _s: _no_sleep(),
            )
            try:
                sent_tick1 = await worker.tick()
                # Tiến đồng hồ qua hạn hết hiệu lực cả dec_a/dec_exp (45 phút)
                clock["now"] = t0 + timedelta(minutes=45)
                sent_tick2 = await worker.tick()
                return {
                    "sent_tick1": sent_tick1,
                    "sent_tick2": sent_tick2,
                    "texts": [msg[1] for msg in sender.messages],
                }
            finally:
                await engine.dispose()

        out = asyncio.run(_run())
        rows: list[tuple[str, str, str, str | None]] = []
        for b_id in (BOT, bot2):
            connection.execute(
                "SELECT set_config('app.workspace_id', %s, false), "
                "set_config('app.bot_id', %s, false)",
                (str(WORKSPACE), str(b_id)),
            )
            for row in connection.execute(
                "SELECT decision_id, event_kind, reason_code, status, last_error_code "
                "FROM telegram_signal_lifecycle_notification "
                "WHERE workspace_id=%s AND bot_id=%s",
                (WORKSPACE, b_id),
            ).fetchall():
                rows.append(
                    (str(row[0]), str(row[1]), str(row[3]), None if row[4] is None else str(row[4]))
                )

        inv_rows = [r for r in rows if r[0] == str(inv_dec) and r[1] == "INVALIDATION"]
        exp_rows = [r for r in rows if r[0] == str(exp_dec) and r[1] == "EXPIRY"]
        flt_rows = [
            r for r in rows if r[2] == "FILTERED" and r[3] == "SIGNAL_NOTIFICATION_TYPE_DISABLED"
        ]
        assert inv_rows == [(str(inv_dec), "INVALIDATION", "SENT", None)], rows
        assert exp_rows == [(str(exp_dec), "EXPIRY", "SENT", None)], rows
        assert len(flt_rows) == 1, rows
        assert any("TÍN HIỆU MẤT HIỆU LỰC" in t for t in out["texts"]), out["texts"]
        assert any("TÍN HIỆU HẾT HIỆU LỰC" in t for t in out["texts"]), out["texts"]
        result = {
            "invalidation_sent": len(inv_rows),
            "expiry_sent": len(exp_rows),
            "expiry_filtered": len(flt_rows),
        }
    else:
        raise AssertionError(phase)
    print(json.dumps(result, default=str))
