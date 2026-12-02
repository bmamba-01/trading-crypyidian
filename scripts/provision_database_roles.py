import os
from pathlib import Path

import psycopg
from psycopg import sql

PROCESS_ROLES = (
    ("crypidian_migrator", "/run/secrets/database_migrator_password"),
    ("crypidian_admin_web", "/run/secrets/database_admin_web_password"),
    ("crypidian_trading_runtime", "/run/secrets/database_trading_runtime_password"),
    ("crypidian_execution_gateway", "/run/secrets/database_execution_gateway_password"),
    ("crypidian_ingestion_worker", "/run/secrets/database_ingestion_worker_password"),
    ("crypidian_signal_worker", "/run/secrets/database_signal_worker_password"),
    ("crypidian_market_signal_worker", "/run/secrets/database_market_signal_worker_password"),
    ("crypidian_candidate_builder", "/run/secrets/database_candidate_builder_password"),
    ("crypidian_replay_writer", "/run/secrets/database_replay_writer_password"),
    ("crypidian_trainer_worker", "/run/secrets/database_trainer_worker_password"),
    ("crypidian_learning_evaluator", "/run/secrets/database_learning_evaluator_password"),
    (
        "crypidian_learning_shadow_observer",
        "/run/secrets/database_learning_shadow_observer_password",
    ),
    ("crypidian_backtest_worker", "/run/secrets/database_backtest_worker_password"),
    ("crypidian_scorer_history", "/run/secrets/database_scorer_history_password"),
    ("crypidian_report_reader", "/run/secrets/database_report_reader_password"),
    (
        "crypidian_admin_report_reader",
        "/run/secrets/database_admin_report_reader_password",
    ),
)


ROLE_SESSION_TIMEOUTS: dict[str, tuple[str, str, str]] = {
    # (statement_timeout, lock_timeout, idle_in_transaction_session_timeout)
    "crypidian_migrator": ("120s", "10s", "60s"),
    "crypidian_admin_web": ("30s", "5s", "15s"),
    "crypidian_trading_runtime": ("15s", "5s", "10s"),
    "crypidian_execution_gateway": ("15s", "5s", "10s"),
}
DEFAULT_WORKER_TIMEOUTS: tuple[str, str, str] = ("60s", "5s", "30s")


def main() -> None:
    """Tạo/xoay mật khẩu, áp timeout theo role (SEC-06) và tách migrator (SEC-04)."""
    admin_password_path = Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"])
    db_name = os.environ["TRADING_BOT_DATABASE_NAME"]
    connection = psycopg.connect(
        host=os.environ["TRADING_BOT_DATABASE_HOST"],
        dbname=db_name,
        user=os.environ["TRADING_BOT_DATABASE_USER"],
        password=admin_password_path.read_text(encoding="utf-8").strip(),
        autocommit=True,
    )
    with connection:
        for role_name, password_path in PROCESS_ROLES:
            password = Path(password_path).read_text(encoding="utf-8").strip()
            if not password:
                raise ValueError(f"Mật khẩu database local rỗng cho role {role_name}")
            role_exists = connection.execute(
                "SELECT 1 FROM pg_roles WHERE rolname = %s", (role_name,)
            ).fetchone()
            action = sql.SQL("ALTER ROLE" if role_exists else "CREATE ROLE")
            role_privilege = (
                sql.SQL(" CREATEROLE")
                if role_name == "crypidian_migrator"
                else sql.SQL(" NOCREATEROLE")
            )
            inheritance = (
                sql.SQL(" NOINHERIT")
                if role_name
                in {
                    "crypidian_signal_worker",
                    "crypidian_market_signal_worker",
                    "crypidian_backtest_worker",
                    "crypidian_candidate_builder",
                    "crypidian_replay_writer",
                    "crypidian_learning_evaluator",
                    "crypidian_learning_shadow_observer",
                    "crypidian_scorer_history",
                    "crypidian_report_reader",
                    "crypidian_admin_report_reader",
                }
                else sql.SQL("")
            )
            statement = sql.SQL(
                "{} {} LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB{} NOBYPASSRLS{}"
            ).format(
                action,
                sql.Identifier(role_name),
                sql.Literal(password),
                role_privilege,
                inheritance,
            )
            connection.execute(statement)

            stmt_timeout, lock_timeout, idle_timeout = ROLE_SESSION_TIMEOUTS.get(
                role_name, DEFAULT_WORKER_TIMEOUTS
            )
            for setting_name, setting_value in (
                ("statement_timeout", stmt_timeout),
                ("lock_timeout", lock_timeout),
                ("idle_in_transaction_session_timeout", idle_timeout),
            ):
                connection.execute(
                    sql.SQL("ALTER ROLE {} SET {} = {}").format(
                        sql.Identifier(role_name),
                        sql.Identifier(setting_name),
                        sql.Literal(setting_value),
                    )
                )
            if role_name == "crypidian_migrator":
                connection.execute(
                    "ALTER ROLE crypidian_migrator SET createrole_self_grant = 'set, inherit'"
                )

        # SEC-04: cấp quyền sở hữu schema public & database cho crypidian_migrator.
        connection.execute(
            sql.SQL("GRANT ALL ON DATABASE {} TO crypidian_migrator").format(
                sql.Identifier(db_name)
            )
        )
        connection.execute("ALTER SCHEMA public OWNER TO crypidian_migrator")
        connection.execute(
            "GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO crypidian_migrator"
        )
        connection.execute(
            "GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public TO crypidian_migrator"
        )
        connection.execute(
            """
            DO $$
            DECLARE
                obj record;
            BEGIN
                FOR obj IN
                    SELECT tablename AS name, 'TABLE' AS kind
                    FROM pg_tables
                    WHERE schemaname = 'public' AND tableowner = current_user
                    UNION ALL
                    SELECT sequencename AS name, 'SEQUENCE' AS kind
                    FROM pg_sequences
                    WHERE schemaname = 'public' AND sequenceowner = current_user
                LOOP
                    IF obj.kind = 'TABLE' THEN
                        EXECUTE format(
                            'ALTER TABLE public.%I OWNER TO crypidian_migrator', obj.name
                        );
                    ELSE
                        EXECUTE format(
                            'ALTER SEQUENCE public.%I OWNER TO crypidian_migrator', obj.name
                        );
                    END IF;
                END LOOP;
            END $$;
            """
        )
    connection.close()
    print("Đã đồng bộ login database, timeout theo role và migrator không superuser.")


if __name__ == "__main__":
    main()
