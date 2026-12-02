"""SEC-01b: cấp quyền trực tiếp tối thiểu trên bảng vận hành, thu hồi nhóm crypidian_app.

Chuyển hoàn toàn `crypidian_trading_runtime` sang grant trực tiếp trên `outbox_event` và
`consumer_receipt`, giới hạn `POLICY workspace_isolation` của 25 bảng vận hành về đúng
các process role được phép, thu hồi toàn bộ quyền trên bảng vận hành khỏi `crypidian_app`
và thu hồi membership `crypidian_app` của `crypidian_trading_runtime`.

Revision ID: o8c9d0e1f2a3
Revises: n7b8c9d0e1f2
"""

from __future__ import annotations

from alembic import op

revision = "o8c9d0e1f2a3"
down_revision = "n7b8c9d0e1f2"
branch_labels = None
depends_on = None

GROUP_ROLE = "crypidian_app"
RUNTIME = "crypidian_trading_runtime"

OUTBOX_TABLES: tuple[str, ...] = ("outbox_event", "consumer_receipt")
MARKET_TABLES: tuple[str, ...] = (
    "market_instrument",
    "market_raw_reference",
    "market_bar",
    "market_funding",
    "market_open_interest",
    "ingestion_cursor",
    "ingestion_gap",
)
FEATURE_TABLES: tuple[str, ...] = ("feature_snapshot",)
RISK_TABLES: tuple[str, ...] = ("risk_reservation", "trade_plan", "risk_decision")
LEDGER_TABLES: tuple[str, ...] = (
    "order_intent",
    "exchange_order",
    "fill",
    "position_event",
    "trade",
    "trade_cost",
    "paper_account_seed",
)
BACKTEST_TABLES: tuple[str, ...] = (
    "backtest_run",
    "backtest_trial",
    "backtest_report",
    "backtest_scenario",
    "backtest_trade_outcome",
)

ALL_OPERATIONAL_TABLES: tuple[str, ...] = (
    *OUTBOX_TABLES,
    *MARKET_TABLES,
    *FEATURE_TABLES,
    *RISK_TABLES,
    *LEDGER_TABLES,
    *BACKTEST_TABLES,
)

# Policy workspace_isolation cũ áp cho PUBLIC; thu hẹp về đúng các role vận hành trực tiếp.
# outbox_event và consumer_receipt đã được d2f4a6c8e0b1 đổi thành app_workspace_access.
RUNTIME_ONLY_POLICIES: tuple[str, ...] = (
    *FEATURE_TABLES,
    *RISK_TABLES,
    *LEDGER_TABLES,
)
TRAINER_ONLY_POLICIES: tuple[str, ...] = BACKTEST_TABLES
MARKET_POLICY_ROLES = (
    "crypidian_trading_runtime, crypidian_trainer_worker, crypidian_ingestion_worker"
)


def upgrade() -> None:
    op.execute(f"GRANT USAGE ON SCHEMA public TO {RUNTIME}")
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON TABLE public.outbox_event TO {RUNTIME}")
    op.execute(f"GRANT SELECT, INSERT ON TABLE public.consumer_receipt TO {RUNTIME}")
    op.execute(f"ALTER POLICY app_workspace_access ON public.outbox_event TO {RUNTIME}")
    op.execute(f"ALTER POLICY app_workspace_access ON public.consumer_receipt TO {RUNTIME}")

    for table in RUNTIME_ONLY_POLICIES:
        op.execute(f'ALTER POLICY workspace_isolation ON public."{table}" TO {RUNTIME}')
    for table in TRAINER_ONLY_POLICIES:
        op.execute(
            f'ALTER POLICY workspace_isolation ON public."{table}" TO crypidian_trainer_worker'
        )
    for table in MARKET_TABLES:
        op.execute(f'ALTER POLICY workspace_isolation ON public."{table}" TO {MARKET_POLICY_ROLES}')

    for table in ALL_OPERATIONAL_TABLES:
        op.execute(f'REVOKE ALL ON TABLE public."{table}" FROM {GROUP_ROLE}')

    op.execute(f"REVOKE {GROUP_ROLE} FROM {RUNTIME}")


def downgrade() -> None:
    op.execute(f"GRANT {GROUP_ROLE} TO {RUNTIME}")
    op.execute(f"ALTER POLICY app_workspace_access ON public.outbox_event TO {GROUP_ROLE}")
    op.execute(f"ALTER POLICY app_workspace_access ON public.consumer_receipt TO {GROUP_ROLE}")

    op.execute(f"GRANT SELECT, INSERT, UPDATE ON TABLE public.outbox_event TO {GROUP_ROLE}")
    op.execute(f"GRANT SELECT, INSERT ON TABLE public.consumer_receipt TO {GROUP_ROLE}")
    op.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE "
        + ", ".join(f'public."{t}"' for t in MARKET_TABLES)
        + f" TO {GROUP_ROLE}"
    )
    op.execute(f"GRANT SELECT, INSERT ON TABLE public.feature_snapshot TO {GROUP_ROLE}")
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON TABLE public.risk_reservation TO {GROUP_ROLE}")
    op.execute(
        f"GRANT SELECT, INSERT ON TABLE public.trade_plan, public.risk_decision TO {GROUP_ROLE}"
    )
    for table in LEDGER_TABLES:
        op.execute(f'GRANT SELECT, INSERT ON TABLE public."{table}" TO {GROUP_ROLE}')
    for table in BACKTEST_TABLES:
        op.execute(f'GRANT SELECT, INSERT ON TABLE public."{table}" TO {GROUP_ROLE}')

    for table in (*RUNTIME_ONLY_POLICIES, *TRAINER_ONLY_POLICIES, *MARKET_TABLES):
        op.execute(f'ALTER POLICY workspace_isolation ON public."{table}" TO PUBLIC')

    op.execute(f"REVOKE SELECT, INSERT, UPDATE ON TABLE public.outbox_event FROM {RUNTIME}")
    op.execute(f"REVOKE SELECT, INSERT ON TABLE public.consumer_receipt FROM {RUNTIME}")
