from pathlib import Path
from uuid import UUID

import pytest
from pydantic import ValidationError

from trading_bot.config.settings import AppSettings
from trading_bot.config.workspace_settings import WorkspaceSettings


def test_settings_default_to_paper_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRADING_BOT_TRADING_MODE", raising=False)

    settings = AppSettings()

    assert settings.trading_mode == "PAPER"


def test_settings_reject_unknown_trading_mode() -> None:
    with pytest.raises(ValidationError):
        AppSettings(trading_mode="REAL")


def test_settings_reject_live_mode_until_readiness_gate_exists() -> None:
    with pytest.raises(ValidationError):
        AppSettings(trading_mode="LIVE")


def test_settings_reject_unknown_process_role() -> None:
    with pytest.raises(ValidationError):
        AppSettings(process_role="unrestricted-worker")


def test_trading_runtime_requires_deployment_workspace_uuid() -> None:
    with pytest.raises(ValidationError, match="runtime_workspace_id"):
        AppSettings(process_role="trading-runtime")


def test_trading_runtime_rejects_non_paper_mode() -> None:
    with pytest.raises(ValidationError, match="PAPER"):
        AppSettings(
            process_role="trading-runtime",
            trading_mode="DEMO",
            runtime_workspace_id=UUID("11111111-1111-1111-1111-111111111111"),
        )


def test_trading_runtime_rejects_invalid_workspace_uuid() -> None:
    with pytest.raises(ValidationError, match="runtime_workspace_id"):
        AppSettings(process_role="trading-runtime", runtime_workspace_id="not-a-uuid")


def test_runtime_workspace_identity_is_not_a_business_setting() -> None:
    workspace_id = UUID("11111111-1111-1111-1111-111111111111")
    settings = AppSettings(process_role="trading-runtime", runtime_workspace_id=workspace_id)

    assert settings.runtime_workspace_id == workspace_id
    assert "runtime_workspace_id" not in WorkspaceSettings.model_fields


def test_trading_runtime_reads_workspace_identity_from_deployment_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = UUID("11111111-1111-1111-1111-111111111111")
    monkeypatch.setenv("TRADING_BOT_RUNTIME_WORKSPACE_ID", str(workspace_id))

    settings = AppSettings(process_role="trading-runtime")

    assert settings.runtime_workspace_id == workspace_id


def test_other_process_roles_do_not_require_workspace_identity() -> None:
    assert AppSettings(process_role="admin-web").runtime_workspace_id is None


def test_other_process_roles_reject_runtime_workspace_identity() -> None:
    with pytest.raises(ValidationError, match="trading-runtime"):
        AppSettings(
            process_role="admin-web",
            runtime_workspace_id=UUID("11111111-1111-1111-1111-111111111111"),
        )


def test_ingestion_worker_requires_deployment_workspace_uuid() -> None:
    with pytest.raises(ValidationError, match="ingestion_workspace_id"):
        AppSettings(process_role="ingestion-worker")


def test_ingestion_worker_reads_workspace_identity_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = UUID("22222222-2222-2222-2222-222222222222")
    monkeypatch.setenv("TRADING_BOT_INGESTION_WORKSPACE_ID", str(workspace_id))

    settings = AppSettings(process_role="ingestion-worker")

    assert settings.ingestion_workspace_id == workspace_id
    assert settings.ingestion_worker_tick_seconds == 5.0


def test_other_process_roles_reject_ingestion_workspace_identity() -> None:
    with pytest.raises(ValidationError, match="ingestion-worker"):
        AppSettings(
            process_role="admin-web",
            ingestion_workspace_id=UUID("22222222-2222-2222-2222-222222222222"),
        )


def test_admin_report_reader_credential_accepts_only_its_admin_role() -> None:
    settings = AppSettings(
        _env_file=None,
        process_role="admin-web",
        admin_report_reader_database_user="crypidian_admin_report_reader",
        admin_report_reader_database_password_file=Path(
            "/run/secrets/database_admin_report_reader_password"
        ),
    )

    assert settings.admin_report_reader_database_user == "crypidian_admin_report_reader"
    assert settings.admin_report_reader_database_password_file == Path(
        "/run/secrets/database_admin_report_reader_password"
    )

    with pytest.raises(ValidationError, match="crypidian_admin_report_reader"):
        AppSettings(
            _env_file=None,
            process_role="admin-web",
            admin_report_reader_database_user="crypidian_admin_web",
            admin_report_reader_database_password_file=Path("/run/secrets/wrong_password"),
        )

    with pytest.raises(ValidationError, match="admin-web"):
        AppSettings(
            _env_file=None,
            process_role="market-signal-worker",
            market_signal_workspace_id=UUID("33333333-3333-4333-8333-333333333333"),
            admin_report_reader_database_user="crypidian_admin_report_reader",
            admin_report_reader_database_password_file=Path(
                "/run/secrets/database_admin_report_reader_password"
            ),
        )


@pytest.mark.parametrize(
    ("user", "password_file"),
    [
        ("crypidian_admin_report_reader", None),
        (None, Path("/run/secrets/database_admin_report_reader_password")),
    ],
)
def test_admin_report_reader_credential_requires_both_identity_fields(
    user: str | None, password_file: Path | None
) -> None:
    with pytest.raises(ValidationError, match="Cần đủ user và password_file"):
        AppSettings(
            _env_file=None,
            process_role="admin-web",
            admin_report_reader_database_user=user,
            admin_report_reader_database_password_file=password_file,
        )


@pytest.mark.parametrize("tick_seconds", [0, -0.1, 300.1])
def test_ingestion_worker_rejects_out_of_bounds_tick_interval(tick_seconds: float) -> None:
    with pytest.raises(ValidationError, match="ingestion_worker_tick_seconds"):
        AppSettings(
            process_role="ingestion-worker",
            ingestion_workspace_id=UUID("22222222-2222-2222-2222-222222222222"),
            ingestion_worker_tick_seconds=tick_seconds,
        )


def test_market_signal_worker_requires_its_own_deployment_workspace_uuid() -> None:
    with pytest.raises(ValidationError, match="market_signal_workspace_id"):
        AppSettings(process_role="market-signal-worker")


def test_market_signal_worker_rejects_all_zero_placeholder_workspace() -> None:
    with pytest.raises(ValidationError, match="placeholder toàn-0"):
        AppSettings(
            process_role="market-signal-worker",
            market_signal_workspace_id=UUID(int=0),
        )


def test_market_signal_worker_reads_workspace_identity_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_id = UUID("33333333-3333-4333-8333-333333333333")
    monkeypatch.setenv("TRADING_BOT_MARKET_SIGNAL_WORKSPACE_ID", str(workspace_id))

    settings = AppSettings(process_role="market-signal-worker")

    assert settings.market_signal_workspace_id == workspace_id
    assert settings.telegram_bot_token_file is None


def test_market_signal_workspace_identity_is_rejected_by_other_roles() -> None:
    with pytest.raises(ValidationError, match="market-signal-worker"):
        AppSettings(
            process_role="signal-worker",
            signal_workspace_id=UUID("22222222-2222-4222-8222-222222222222"),
            telegram_bot_token_file=Path("/run/secrets/telegram_bot_token"),
            market_signal_workspace_id=UUID("33333333-3333-4333-8333-333333333333"),
        )


def test_signal_candidate_age_covers_closed_one_hour_candles() -> None:
    settings = AppSettings(
        process_role="signal-worker",
        signal_workspace_id=UUID("22222222-2222-4222-8222-222222222222"),
        telegram_bot_token_file=Path("/run/secrets/telegram_bot_token"),
    )

    assert settings.signal_worker_max_candidate_age_seconds >= 3600


def test_signal_worker_notification_workspace_list_is_explicit_and_deduplicated() -> None:
    workspace_a = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    workspace_b = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")

    settings = AppSettings(
        process_role="signal-worker",
        signal_workspace_id=workspace_a,
        owner_notification_workspace_ids=f"{workspace_a},{workspace_b}",
        telegram_bot_token_file=Path("/run/secrets/telegram_bot_token"),
    )

    assert settings.owner_notification_workspaces == (workspace_a, workspace_b)


def test_signal_worker_notification_workspaces_fall_back_to_legacy_workspace() -> None:
    workspace_id = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    settings = AppSettings(
        process_role="signal-worker",
        signal_workspace_id=workspace_id,
        telegram_bot_token_file=Path("/run/secrets/telegram_bot_token"),
    )

    assert settings.owner_notification_workspaces == (workspace_id,)


def test_signal_worker_reads_notification_workspace_csv_from_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_a = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    workspace_b = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
    monkeypatch.setenv("TRADING_BOT_SIGNAL_WORKSPACE_ID", str(workspace_a))
    monkeypatch.setenv(
        "TRADING_BOT_OWNER_NOTIFICATION_WORKSPACE_IDS", f"{workspace_a}, {workspace_b}"
    )
    monkeypatch.setenv("TRADING_BOT_TELEGRAM_BOT_TOKEN_FILE", "/run/secrets/telegram_bot_token")

    settings = AppSettings(process_role="signal-worker")

    assert settings.owner_notification_workspaces == (workspace_a, workspace_b)


def test_signal_worker_rejects_zero_legacy_workspace_id() -> None:
    with pytest.raises(ValidationError, match="UUID toàn-0"):
        AppSettings(
            process_role="signal-worker",
            signal_workspace_id=UUID(int=0),
            telegram_bot_token_file=Path("/run/secrets/telegram_bot_token"),
        )


@pytest.mark.parametrize(
    "workspace_ids",
    [
        "00000000-0000-0000-0000-000000000000",
        "not-a-uuid",
        "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa,aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
    ],
)
def test_signal_worker_notification_workspace_list_rejects_invalid_ids(
    workspace_ids: str,
) -> None:
    with pytest.raises(ValidationError, match="owner_notification_workspace_ids"):
        AppSettings(
            process_role="signal-worker",
            signal_workspace_id=UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"),
            owner_notification_workspace_ids=workspace_ids,
            telegram_bot_token_file=Path("/run/secrets/telegram_bot_token"),
        )


def test_non_signal_process_cannot_configure_notification_workspaces() -> None:
    with pytest.raises(ValidationError, match="signal-worker"):
        AppSettings(
            process_role="admin-web",
            owner_notification_workspace_ids="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        )


def test_settings_load_mode_from_local_environment_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TRADING_BOT_TRADING_MODE", raising=False)
    (tmp_path / ".env").write_text("TRADING_BOT_TRADING_MODE=DEMO\n", encoding="utf-8")

    assert AppSettings().trading_mode == "DEMO"


def test_settings_ignore_non_prefixed_compose_keys_in_dotenv_but_forbid_unknown_prefixed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TRADING_BOT_TRADING_MODE", raising=False)
    (tmp_path / ".env").write_text(
        "CRYPIDIAN_APP_IMAGE=crypidian-app:codex-realtime\nTRADING_BOT_TRADING_MODE=DEMO\n",
        encoding="utf-8",
    )

    assert AppSettings().trading_mode == "DEMO"

    with pytest.raises(ValidationError):
        AppSettings(unknown_field="unexpected")  # type: ignore[call-arg]


def test_backtest_worker_uses_dedicated_replay_writer_credentials() -> None:
    workspace_id = UUID("44444444-4444-4444-8444-444444444444")
    settings = AppSettings(
        process_role="backtest-worker",
        backtest_worker_workspace_id=workspace_id,
        database_user="crypidian_backtest_worker",
        database_password_file=Path("/run/secrets/database_backtest_worker_password"),
        backtest_replay_database_user="crypidian_replay_writer",
        backtest_replay_database_password_file=Path("/run/secrets/database_replay_writer_password"),
    )

    assert settings.backtest_replay_database_user == "crypidian_replay_writer"
    assert settings.backtest_replay_database_password_file == Path(
        "/run/secrets/database_replay_writer_password"
    )


def test_backtest_worker_requires_a_separate_replay_writer_identity() -> None:
    with pytest.raises(ValidationError, match="replay-writer"):
        AppSettings(
            process_role="backtest-worker",
            backtest_worker_workspace_id=UUID("44444444-4444-4444-8444-444444444444"),
            database_user="crypidian_backtest_worker",
            database_password_file=Path("/run/secrets/database_backtest_worker_password"),
        )


def test_backtest_worker_rejects_trainer_as_replay_writer() -> None:
    with pytest.raises(ValidationError, match="crypidian_replay_writer"):
        AppSettings(
            process_role="backtest-worker",
            backtest_worker_workspace_id=UUID("44444444-4444-4444-8444-444444444444"),
            database_user="crypidian_backtest_worker",
            database_password_file=Path("/run/secrets/database_backtest_worker_password"),
            backtest_replay_database_user="crypidian_trainer_worker",
            backtest_replay_database_password_file=Path(
                "/run/secrets/database_trainer_worker_password"
            ),
        )


def test_trainer_worker_requires_its_dedicated_paper_database_role() -> None:
    workspace_id = UUID("55555555-5555-4555-8555-555555555555")
    settings = AppSettings(
        process_role="trainer-worker",
        trading_mode="PAPER",
        database_user="crypidian_trainer_worker",
        database_password_file=Path("/run/secrets/database_trainer_worker_password"),
        learning_training_workspace_id=workspace_id,
    )

    assert settings.database_user == "crypidian_trainer_worker"
    assert settings.learning_training_workspace_id == workspace_id


def test_trainer_worker_rejects_admin_database_role_and_demo_mode() -> None:
    with pytest.raises(ValidationError, match="login database trainer riêng"):
        AppSettings(
            process_role="trainer-worker",
            database_user="crypidian_admin_web",
            database_password_file=Path("/run/secrets/admin_password"),
            learning_training_workspace_id=UUID("55555555-5555-4555-8555-555555555555"),
        )
    with pytest.raises(ValidationError, match="PAPER"):
        AppSettings(
            process_role="trainer-worker",
            trading_mode="DEMO",
            database_user="crypidian_trainer_worker",
            database_password_file=Path("/run/secrets/database_trainer_worker_password"),
            learning_training_workspace_id=UUID("55555555-5555-4555-8555-555555555555"),
        )


def test_trainer_worker_requires_a_workspace_and_rejects_it_for_other_roles() -> None:
    with pytest.raises(ValidationError, match="learning_training_workspace_id"):
        AppSettings(
            process_role="trainer-worker",
            database_user="crypidian_trainer_worker",
            database_password_file=Path("/run/secrets/database_trainer_worker_password"),
        )

    with pytest.raises(ValidationError, match="chỉ dành cho process_role trainer-worker"):
        AppSettings(
            process_role="admin-web",
            learning_training_workspace_id=UUID("55555555-5555-4555-8555-555555555555"),
        )


def test_scorer_evaluation_policy_uses_versioned_conservative_defaults() -> None:
    settings = AppSettings()
    policy = settings.scorer_test_evaluation_policy()

    assert policy.policy_version == "wp06-scorer-test-v1"
    assert policy.minimum_sample_count == 1_000
    assert policy.minimum_class_support == 100
    assert policy.maximum_calibration_error == 0.05
    assert policy.maximum_log_loss_regression == 0.01
    assert policy.maximum_brier_regression == 0.01
    assert policy.minimum_coverage == 0.80
    assert policy.minimum_candidate_retention == 0.20
    assert policy.maximum_false_veto_rate == 0.10
    assert policy.approve_probability_threshold == 0.60
    assert policy.minimum_confidence == 0.55
    assert policy.reliability_bin_count == 10
    assert policy.maximum_standardized_feature_deviation == 6.0
    assert policy.runtime_inference_timeout_ms == 100


def test_scorer_evaluation_policy_reads_all_versioned_environment_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    values = {
        "TRADING_BOT_SCORER_TEST_POLICY_VERSION": "wp06-scorer-test-canary-v2",
        "TRADING_BOT_SCORER_TEST_POLICY_MINIMUM_SAMPLE_COUNT": "1200",
        "TRADING_BOT_SCORER_TEST_POLICY_MINIMUM_CLASS_SUPPORT": "120",
        "TRADING_BOT_SCORER_TEST_POLICY_MAXIMUM_CALIBRATION_ERROR": "0.04",
        "TRADING_BOT_SCORER_TEST_POLICY_MAXIMUM_LOG_LOSS_REGRESSION": "0.02",
        "TRADING_BOT_SCORER_TEST_POLICY_MAXIMUM_BRIER_REGRESSION": "0.015",
        "TRADING_BOT_SCORER_TEST_POLICY_MINIMUM_COVERAGE": "0.85",
        "TRADING_BOT_SCORER_TEST_POLICY_MINIMUM_CANDIDATE_RETENTION": "0.25",
        "TRADING_BOT_SCORER_TEST_POLICY_MAXIMUM_FALSE_VETO_RATE": "0.08",
        "TRADING_BOT_SCORER_TEST_POLICY_APPROVE_PROBABILITY_THRESHOLD": "0.62",
        "TRADING_BOT_SCORER_TEST_POLICY_MINIMUM_CONFIDENCE": "0.56",
        "TRADING_BOT_SCORER_TEST_POLICY_RELIABILITY_BIN_COUNT": "12",
        "TRADING_BOT_SCORER_TEST_POLICY_MAXIMUM_STANDARDIZED_FEATURE_DEVIATION": "7.5",
        "TRADING_BOT_SCORER_TEST_POLICY_RUNTIME_INFERENCE_TIMEOUT_MS": "250",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)

    policy = AppSettings().scorer_test_evaluation_policy()

    assert policy.policy_version == "wp06-scorer-test-canary-v2"
    assert policy.minimum_sample_count == 1_200
    assert policy.minimum_class_support == 120
    assert policy.maximum_calibration_error == 0.04
    assert policy.maximum_log_loss_regression == 0.02
    assert policy.maximum_brier_regression == 0.015
    assert policy.minimum_coverage == 0.85
    assert policy.minimum_candidate_retention == 0.25
    assert policy.maximum_false_veto_rate == 0.08
    assert policy.approve_probability_threshold == 0.62
    assert policy.minimum_confidence == 0.56
    assert policy.reliability_bin_count == 12
    assert policy.maximum_standardized_feature_deviation == 7.5
    assert policy.runtime_inference_timeout_ms == 250


def test_scorer_evaluation_policy_rejects_impossible_sample_support() -> None:
    with pytest.raises(ValidationError, match="minimum_sample_count"):
        AppSettings(
            scorer_test_policy_minimum_sample_count=200,
            scorer_test_policy_minimum_class_support=100,
        )


def test_scorer_evaluation_policy_environment_change_changes_immutable_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    default_hash = AppSettings().scorer_test_evaluation_policy().policy_hash
    monkeypatch.setenv(
        "TRADING_BOT_SCORER_TEST_POLICY_MAXIMUM_STANDARDIZED_FEATURE_DEVIATION", "6.1"
    )

    changed_hash = AppSettings().scorer_test_evaluation_policy().policy_hash

    assert changed_hash != default_hash


def test_scorer_active_modes_are_locked_by_default_and_share_environment_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert AppSettings().scorer_active_modes_enabled is False

    monkeypatch.setenv("TRADING_BOT_SCORER_ACTIVE_MODES_ENABLED", "true")

    assert AppSettings().scorer_active_modes_enabled is True


def test_scorer_evaluation_policy_rejects_out_of_range_environment_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TRADING_BOT_SCORER_TEST_POLICY_MAXIMUM_FALSE_VETO_RATE", "1.01")

    with pytest.raises(ValidationError, match="scorer_test_policy_maximum_false_veto_rate"):
        AppSettings()


@pytest.mark.parametrize(
    "field_name",
    [
        "scorer_test_policy_maximum_log_loss_regression",
        "scorer_test_policy_maximum_brier_regression",
    ],
)
@pytest.mark.parametrize("invalid_value", [float("inf"), float("-inf"), float("nan")])
def test_scorer_evaluation_policy_rejects_nonfinite_regression_limits(
    field_name: str, invalid_value: float
) -> None:
    with pytest.raises(ValidationError, match=field_name):
        AppSettings(**{field_name: invalid_value})


def test_scorer_evaluation_policy_rejects_invalid_ood_distance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "TRADING_BOT_SCORER_TEST_POLICY_MAXIMUM_STANDARDIZED_FEATURE_DEVIATION", "nan"
    )

    with pytest.raises(
        ValidationError, match="scorer_test_policy_maximum_standardized_feature_deviation"
    ):
        AppSettings()


def test_scorer_evaluation_policy_rejects_nonpositive_runtime_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TRADING_BOT_SCORER_TEST_POLICY_RUNTIME_INFERENCE_TIMEOUT_MS", "0")

    with pytest.raises(ValidationError, match="scorer_test_policy_runtime_inference_timeout_ms"):
        AppSettings()


def test_learning_shadow_observer_requires_its_dedicated_paper_role() -> None:
    workspace_id = UUID("66666666-6666-4666-8666-666666666666")
    settings = AppSettings(
        process_role="learning-shadow-observer",
        trading_mode="PAPER",
        database_user="crypidian_learning_shadow_observer",
        database_password_file=Path("/run/secrets/database_learning_shadow_observer_password"),
        learning_shadow_observer_workspace_id=workspace_id,
    )

    assert settings.learning_shadow_observer_workspace_id == workspace_id
    assert settings.learning_shadow_observer_poll_seconds == 5.0


def test_learning_shadow_observer_rejects_missing_workspace_or_wrong_database_identity() -> None:
    with pytest.raises(ValidationError, match="learning_shadow_observer_workspace_id"):
        AppSettings(
            process_role="learning-shadow-observer",
            database_user="crypidian_learning_shadow_observer",
            database_password_file=Path("/run/secrets/database_learning_shadow_observer_password"),
        )

    with pytest.raises(ValidationError, match="login database observer riêng"):
        AppSettings(
            process_role="learning-shadow-observer",
            database_user="crypidian_admin_web",
            database_password_file=Path("/run/secrets/database_learning_shadow_observer_password"),
            learning_shadow_observer_workspace_id=UUID("66666666-6666-4666-8666-666666666666"),
        )

    with pytest.raises(ValidationError, match="PAPER"):
        AppSettings(
            process_role="learning-shadow-observer",
            trading_mode="DEMO",
            database_user="crypidian_learning_shadow_observer",
            database_password_file=Path("/run/secrets/database_learning_shadow_observer_password"),
            learning_shadow_observer_workspace_id=UUID("66666666-6666-4666-8666-666666666666"),
        )


def test_learning_shadow_observer_workspace_is_confined_to_its_process_role() -> None:
    with pytest.raises(ValidationError, match="chỉ dành cho process_role learning-shadow-observer"):
        AppSettings(
            process_role="admin-web",
            learning_shadow_observer_workspace_id=UUID("66666666-6666-4666-8666-666666666666"),
        )


def test_live_ingestion_is_disabled_by_default_and_builds_sorted_subscriptions() -> None:
    workspace_id = UUID("22222222-2222-2222-2222-222222222222")
    default = AppSettings(process_role="ingestion-worker", ingestion_workspace_id=workspace_id)
    enabled = AppSettings(
        process_role="ingestion-worker",
        ingestion_workspace_id=workspace_id,
        ingestion_live_symbols=" ETHUSDT,BTCUSDT ",
        ingestion_live_timeframes="1h,15m",
    )

    assert default.ingestion_live_subscriptions == ()
    assert enabled.ingestion_live_subscriptions == (
        ("BTCUSDT", "15m"),
        ("BTCUSDT", "1h"),
        ("ETHUSDT", "15m"),
        ("ETHUSDT", "1h"),
    )


@pytest.mark.parametrize(
    ("symbols", "timeframes"),
    [
        ("btcusdt", "15m"),
        ("BTC/USDT", "15m"),
        ("BTCUSDT,BTCUSDT", "15m"),
        ("BTCUSDT", "7m"),
        ("BTCUSDT", "1M"),
        ("BTCUSDT", ""),
        (",".join(f"COIN{index}USDT" for index in range(101)), "15m,1h,4h"),
    ],
)
def test_live_ingestion_rejects_invalid_symbols_or_timeframes(
    symbols: str, timeframes: str
) -> None:
    with pytest.raises(ValidationError, match="ingestion_live"):
        AppSettings(
            process_role="ingestion-worker",
            ingestion_workspace_id=UUID("22222222-2222-2222-2222-222222222222"),
            ingestion_live_symbols=symbols,
            ingestion_live_timeframes=timeframes,
        )


def test_other_process_roles_reject_live_ingestion_symbols() -> None:
    with pytest.raises(ValidationError, match="ingestion_live_symbols"):
        AppSettings(process_role="admin-web", ingestion_live_symbols="BTCUSDT")


def test_live_event_streams_are_off_by_default_and_ordered_when_enabled() -> None:
    workspace_id = UUID("22222222-2222-2222-2222-222222222222")
    default = AppSettings(
        process_role="ingestion-worker",
        ingestion_workspace_id=workspace_id,
        ingestion_live_symbols="BTCUSDT",
    )
    enabled = AppSettings(
        process_role="ingestion-worker",
        ingestion_workspace_id=workspace_id,
        ingestion_live_symbols="BTCUSDT",
        ingestion_live_events="trade_flow, mark_price",
    )

    assert default.ingestion_live_event_kinds == ()
    assert enabled.ingestion_live_event_kinds == ("mark_price", "trade_flow")


@pytest.mark.parametrize(
    ("symbols", "events"),
    [("BTCUSDT", "depth"), ("BTCUSDT", "mark_price,mark_price"), ("", "mark_price")],
)
def test_live_event_streams_reject_unknown_duplicate_or_symbolless_config(
    symbols: str, events: str
) -> None:
    with pytest.raises(ValidationError, match="ingestion_live_events"):
        AppSettings(
            process_role="ingestion-worker",
            ingestion_workspace_id=UUID("22222222-2222-2222-2222-222222222222"),
            ingestion_live_symbols=symbols,
            ingestion_live_events=events,
        )
