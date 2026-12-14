"""Unit test cho LiveMonitorService (LIVE-MON, CRY-429): quyền, con trỏ và ghép trạng thái."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest

from trading_bot.adapters.database.repositories.live_monitor import LiveMonitorRepository
from trading_bot.application.live_monitor import LiveMonitorService
from trading_bot.auth.policy import Principal, Role
from trading_bot.domain.monitoring.live_monitor import LiveCursor

NOW = datetime(2026, 11, 17, 12, 0, tzinfo=UTC)
WORKSPACE = UUID("9b2299f1-a58e-45c7-b0ad-83feb0862510")
BOT_A = UUID("11111111-1111-4111-8111-111111111111")
BOT_B = UUID("22222222-2222-4222-8222-222222222222")
BOT_DENIED = UUID("33333333-3333-4333-8333-333333333333")
BOT_FOREIGN = UUID("44444444-4444-4444-8444-444444444444")
PRINCIPAL = Principal(
    user_id=UUID(int=1),
    membership_id=UUID(int=2),
    workspace_id=WORKSPACE,
    roles=frozenset({Role.ANALYST_REVIEWER}),
    mfa_verified_at=NOW,
)


class FakeUnit:
    last: FakeUnit

    def __init__(self, sessions: Any, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.session = object()
        FakeUnit.last = self

    async def __aenter__(self) -> FakeUnit:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


class FakeGrants:
    def __init__(self, session: object) -> None:
        pass

    async def require(self, principal: Principal, *, bot_id: UUID, permission: str) -> None:
        if bot_id == BOT_DENIED:
            raise PermissionError("no grant")


class FakeRepository:
    rows: list[dict[str, Any]] = []
    calls: list[tuple[str, Any]] = []
    outbox_payload: dict[str, Any] = {
        "pending": 0,
        "oldest": None,
        "unconsumed_pending": 7,
        "retrying": 0,
        "processing": 0,
        "dead_lettered": 0,
    }

    def __init__(self, session: object) -> None:
        pass

    async def events(self, *, workspace_id: UUID, bot_ids: list[UUID], since: Any) -> Any:
        FakeRepository.calls.append(("events", (list(bot_ids), since)))
        return list(FakeRepository.rows), since or LiveCursor(await self.event_snapshot_at()), False

    async def event_snapshot_at(self) -> datetime:
        return NOW + timedelta(milliseconds=5)

    async def database_now(self) -> datetime:
        return NOW + timedelta(milliseconds=5)

    async def open_positions(self, *, workspace_id: UUID, bot_ids: list[UUID]) -> Any:
        FakeRepository.calls.append(("open_positions", list(bot_ids)))
        return [
            {
                "trade_id": "t1",
                "bot_id": BOT_A,
                "symbol": "BTCUSDT",
                "side": "LONG",
                "quote_asset": "USDT",
                "opened_at": NOW - timedelta(minutes=5),
                "entry_fills": [{"price": Decimal("100"), "quantity": Decimal("1")}],
                "exit_quantity": Decimal(0),
                "initial_stop": "90",
                "current_stop": None,
                "target": "120",
                "funding_total": Decimal("0"),
                "fee_total": Decimal("0.1"),
            }
        ]

    async def latest_prices(self, *, workspace_id: UUID, symbols: list[str]) -> Any:
        return {"BTCUSDT": {"price": Decimal("95"), "at": NOW, "source": "MARK"}}

    async def equity_inputs(self, *, workspace_id: UUID, bot_ids: Any, day_start: Any) -> Any:
        return {
            "seeds": {
                BOT_A: {"initial_equity": Decimal("1000"), "quote_asset": "USDT"},
                BOT_B: {"initial_equity": Decimal("500"), "quote_asset": "USDT"},
            },
            "per_bot": {
                BOT_A: {
                    "realized": Decimal("20"),
                    "peak_realized": Decimal("40"),
                    "closed_count": 3,
                }
            },
            "curve": [(NOW - timedelta(hours=1), Decimal("20"))],
            "before": None,
            "today": {BOT_A: Decimal("-15")},
        }

    async def feed_clock(self, *, workspace_id: UUID) -> Any:
        return {"latest_bar_close_at": NOW - timedelta(seconds=30), "latest_mark_at": None}

    async def outbox_stats(self, *, workspace_id: UUID) -> Any:
        return dict(FakeRepository.outbox_payload)

    async def runtime_heartbeats(self, *, workspace_id: UUID, bot_ids: Any) -> Any:
        return {BOT_A: NOW - timedelta(seconds=10)}


def _service() -> LiveMonitorService:
    FakeRepository.calls = []
    return LiveMonitorService(
        sessions=object(),  # type: ignore[arg-type]
        report_reader_sessions=object(),  # type: ignore[arg-type]
        unit_of_work=FakeUnit,
        repository=FakeRepository,
        grants=FakeGrants,
        clock=lambda: NOW,
    )


RUNTIME = {
    str(BOT_A): {
        "id": str(BOT_A),
        "name": "A",
        "status": "ENABLED",
        "entry_state": "ENABLED",
        "readiness": "READY",
        "entry_allowed": True,
        "workspace_kill_state": "ACTIVE",
    },
    str(BOT_B): {"id": str(BOT_B), "name": "B", "status": "ENABLED", "entry_allowed": False},
    str(BOT_DENIED): {"id": str(BOT_DENIED), "name": "D", "status": "ENABLED"},
}


def _read(**kwargs: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "bot_ids": [BOT_A, BOT_B, BOT_DENIED, BOT_FOREIGN, BOT_A],
        "since": None,
        "include_state": False,
        "runtime": RUNTIME,
    }
    return asyncio.run(_service().read(PRINCIPAL, **(params | kwargs)))


def test_only_visible_and_granted_bots_are_read_in_read_only_snapshot() -> None:
    FakeRepository.rows = []
    result = _read()
    assert result["bot_ids"] == [str(BOT_A), str(BOT_B)]
    assert FakeRepository.calls[0] == ("events", ([BOT_A, BOT_B], None))
    assert FakeUnit.last.kwargs["snapshot_read_only"] is True
    assert FakeUnit.last.kwargs["workspace_id"] == WORKSPACE
    assert FakeUnit.last.kwargs["actor_membership_id"] == PRINCIPAL.membership_id
    assert result["state"] is None
    # Lượt đầu không có sự kiện: con trỏ là giờ DB.
    assert result["cursor"] == LiveCursor(NOW + timedelta(milliseconds=5)).encode()


def test_cursor_is_forwarded_to_repository() -> None:
    FakeRepository.rows = []
    since = LiveCursor(NOW - timedelta(minutes=1))
    result = _read(since=since)
    assert FakeRepository.calls[0][1][1] == since
    assert result["cursor"] == since.encode()


def test_cursor_resumes_tied_rows_without_holding_back_another_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot_at = NOW - timedelta(seconds=5)
    current = NOW + timedelta(milliseconds=5)
    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript(
            "CREATE TABLE order_intent (id, workspace_id, bot_id, created_at, symbol, side, "
            "quantity, status, mode); "
            "CREATE TABLE risk_reservation (id, workspace_id, bot_id, created_at, symbol, "
            "reserved_risk, status);"
        )
        conn.execute(
            "INSERT INTO risk_reservation VALUES (?, ?, ?, ?, 'BTCUSDT', '1', 'RESERVED')",
            (str(UUID(int=500)), str(WORKSPACE), str(BOT_A), NOW.isoformat()),
        )
        order_at = snapshot_at + timedelta(seconds=1)
        conn.executemany(
            "INSERT INTO order_intent VALUES (?, ?, ?, ?, 'BTCUSDT', 'LONG', '1', "
            "'ACCEPTED', 'PAPER')",
            [
                (str(UUID(int=n)), str(WORKSPACE), str(BOT_A), order_at.isoformat())
                for n in range(1, 222)
            ],
        )

        async def rows(_repository: object, query: str, params: dict[str, Any]) -> list[dict]:
            if "FROM order_intent o" not in query and "FROM risk_reservation r" not in query:
                return []
            query = query.replace("ANY(:bot_ids)", ":bot_id")
            bindings = {
                key: value.isoformat() if isinstance(value, datetime) else str(value)
                for key, value in params.items()
            }
            bindings["bot_id"] = str(BOT_A)
            return [
                dict(row)
                | {
                    "id": UUID(row["id"]),
                    "recorded_at": datetime.fromisoformat(row["recorded_at"]),
                    "occurred_at": datetime.fromisoformat(row["occurred_at"]),
                }
                for row in conn.execute(query, bindings)
            ]

        monkeypatch.setattr(FakeRepository, "_rows", rows, raising=False)

        async def event_snapshot_at(_repository: object) -> datetime:
            return current

        monkeypatch.setattr(FakeRepository, "event_snapshot_at", event_snapshot_at)
        monkeypatch.setattr(FakeRepository, "events", LiveMonitorRepository.events)
        monkeypatch.setattr(
            FakeRepository, "_event_rows", LiveMonitorRepository._event_rows, raising=False
        )
        monkeypatch.setattr(
            FakeRepository, "_event_page", LiveMonitorRepository._event_page, raising=False
        )
        first = _read(since=LiveCursor(snapshot_at))
        assert [event["id"] for event in first["events"]] == [
            *(f"order:{UUID(int=n)}" for n in range(1, 201)),
            f"reservation:{UUID(int=500)}",
        ]
        assert first["has_more"] is True
        second = _read(since=LiveCursor.parse(first["cursor"]))
        assert [event["id"] for event in second["events"] if not event["rechecked"]] == [
            f"order:{UUID(int=n)}" for n in range(201, 222)
        ]
        assert second["has_more"] is False
        conn.execute(
            "INSERT INTO risk_reservation VALUES (?, ?, ?, ?, 'BTCUSDT', '1', 'RESERVED')",
            (str(UUID(int=499)), str(WORKSPACE), str(BOT_A), NOW.isoformat()),
        )
        current = NOW + timedelta(seconds=1)
        soon = _read(since=LiveCursor.parse(second["cursor"]))
        assert any(event["id"] == f"reservation:{UUID(int=499)}" for event in soon["events"])
        conn.execute(
            "INSERT INTO order_intent VALUES (?, ?, ?, ?, 'BTCUSDT', 'LONG', '1', "
            "'ACCEPTED', 'PAPER')",
            (str(UUID(int=0)), str(WORKSPACE), str(BOT_A), order_at.isoformat()),
        )
        current = order_at + timedelta(seconds=29)
        before = _read(since=LiveCursor.parse(second["cursor"]))
        assert all(event["id"] != f"order:{UUID(int=0)}" for event in before["events"])
        current = order_at + timedelta(seconds=31)
        recheck = _read(since=LiveCursor.parse(before["cursor"]))
        assert recheck["has_more"] is True
        assert recheck["events"][0]["id"] == f"order:{UUID(int=0)}"
        assert all(event["rechecked"] for event in recheck["events"])
        tail = _read(since=LiveCursor.parse(recheck["cursor"]))
        assert [event["id"] for event in tail["events"] if event["kind"] == "ORDER_ACCEPTED"] == [
            f"order:{UUID(int=n)}" for n in range(200, 222)
        ]
        after = _read(since=LiveCursor.parse(tail["cursor"]))
        assert all(event["kind"] != "ORDER_ACCEPTED" for event in after["events"])

        # Lượt đầu chỉ hiện 60 hàng, nhưng hàng commit trễ dưới mốc đó vẫn thuộc cửa sổ đọc lại.
        late = str(UUID(int=42))
        conn.execute("DELETE FROM order_intent WHERE id = ?", (late,))
        current = order_at + timedelta(seconds=3)
        first = _read()
        assert len(first["events"]) == 60
        conn.execute(
            "INSERT INTO order_intent VALUES (?, ?, ?, ?, 'BTCUSDT', 'LONG', '1', "
            "'ACCEPTED', 'PAPER')",
            (late, str(WORKSPACE), str(BOT_A), order_at.isoformat()),
        )
        current = order_at + timedelta(seconds=31)
        settled_page = _read(since=LiveCursor.parse(first["cursor"]))
        assert any(event["id"] == f"order:{late}" for event in settled_page["events"])


def test_state_combines_positions_equity_health_and_bots() -> None:
    FakeRepository.outbox_payload = {
        "pending": 0,
        "oldest": None,
        "unconsumed_pending": 7,
        "retrying": 0,
        "processing": 0,
        "dead_lettered": 0,
    }
    FakeRepository.rows = []
    state = _read(include_state=True)["state"]
    assert "_db_now" not in state
    (position,) = state["positions"]
    assert position["unrealized_pnl"] == "-5"
    assert position["r_multiple"] == "-0.50"
    bots = {bot["id"]: bot for bot in state["bots"]}
    assert set(bots) == {str(BOT_A), str(BOT_B)}
    assert bots[str(BOT_A)]["equity"]["equity"] == "1015"  # 1000 + 20 − 5
    assert bots[str(BOT_A)]["equity"]["peak"] == "1040"
    assert bots[str(BOT_A)]["heartbeat_age_seconds"] == 10
    assert bots[str(BOT_A)]["heartbeat_stale"] is False
    assert bots[str(BOT_B)]["heartbeat_stale"] is True
    assert bots[str(BOT_A)]["entry_allowed"] is True
    assert bots[str(BOT_B)]["entry_allowed"] is False
    assert bots[str(BOT_A)]["net_today"] == "-15"
    assert bots[str(BOT_B)]["net_today"] == "0"
    assert bots[str(BOT_B)]["equity"]["unrealized_pnl"] == "0"
    assert state["equity"]["equity"] == "1515"  # 1500 + 20 − 5
    assert state["equity"]["net_today"] == "-15"
    assert state["health"]["outbox"]["unconsumed_pending"] == 7
    assert state["health"]["outbox"]["retrying"] == 0
    assert state["health"]["outbox"]["processing"] == 0
    assert state["health"]["outbox"]["dead_lettered"] == 0
    assert state["health"]["clock"]["skew_ms"] == 5
    assert state["health"]["breaker"]["state"] == "UNKNOWN"
    assert set(state["health"]["breaker"]["unknown_fields"]) == {
        "consecutive_api_errors",
        "reconciliation_discrepancy_count",
        "unknown_order_count",
    }
    assert state["workspace"]["kill_state"] == "ACTIVE"


def test_unclassified_outbox_lag_is_visible_and_reaches_breaker() -> None:
    FakeRepository.rows = []
    FakeRepository.outbox_payload = {
        "pending": 4,
        "oldest": NOW - timedelta(seconds=90),
        "unconsumed_pending": 2,
        "retrying": 1,
        "processing": 1,
        "dead_lettered": 3,
    }
    try:
        state = _read(include_state=True)["state"]
    finally:
        FakeRepository.outbox_payload = {
            "pending": 0,
            "oldest": None,
            "unconsumed_pending": 7,
            "retrying": 0,
            "processing": 0,
            "dead_lettered": 0,
        }

    assert state["health"]["outbox"]["lag_seconds"] == 90
    assert state["health"]["outbox"]["pending"] == 4
    assert state["health"]["outbox"]["unconsumed_pending"] == 2
    assert state["health"]["outbox"]["retrying"] == 1
    assert state["health"]["outbox"]["processing"] == 1
    assert state["health"]["outbox"]["dead_lettered"] == 3
    assert state["health"]["breaker"]["state"] == "OPEN"
    assert state["health"]["breaker"]["reasons"] == ["OUTBOX_QUEUE_LAG"]


@pytest.mark.parametrize("keep_known", [True, False])
def test_missing_position_price_invalidates_bot_and_combined_equity(
    monkeypatch: pytest.MonkeyPatch, keep_known: bool
) -> None:
    original = FakeRepository.open_positions

    async def open_positions(self: FakeRepository, **scope: Any) -> list[dict[str, Any]]:
        (priced,) = await original(self, **scope)
        unpriced = priced | {"trade_id": "t2", "symbol": "ETHUSDT"}
        return [priced, unpriced] if keep_known else [unpriced]

    monkeypatch.setattr(FakeRepository, "open_positions", open_positions)
    state = _read(include_state=True)["state"]
    for equity in (state["equity"], state["bots"][0]["equity"]):
        assert equity["equity"] is None
        assert equity["unrealized_pnl"] is None
        assert equity["drawdown_pct"] is None
    assert state["bots"][0]["equity"]["realized_pnl"] == "20"
    assert state["bots"][1]["equity"]["equity"] == "500"
    assert "drawdown_pct" in state["health"]["breaker"]["unknown_fields"]


def test_missing_bot_seed_does_not_show_partial_combined_equity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = FakeRepository.equity_inputs

    async def equity_inputs(self: FakeRepository, **scope: Any) -> dict[str, Any]:
        result = await original(self, **scope)
        del result["seeds"][BOT_B]
        return result

    monkeypatch.setattr(FakeRepository, "equity_inputs", equity_inputs)
    state = _read(include_state=True)["state"]
    assert state["bots"][0]["equity"]["equity"] == "1015"
    assert state["bots"][1]["equity"]["equity"] is None
    assert state["equity"]["equity"] is None
    assert state["equity"]["drawdown_pct"] is None


def test_scope_without_readable_bots_does_not_show_healthy_defaults() -> None:
    state = _read(include_state=True, bot_ids=[BOT_DENIED], runtime={})["state"]
    assert state["workspace"]["kill_state"] is None
    assert state["health"]["clock"]["skew_ms"] is None
    assert state["health"]["outbox"]["pending"] is None
    assert state["health"]["outbox"]["lag_seconds"] is None
    assert state["health"]["breaker"]["state"] == "UNKNOWN"
    assert state["equity"]["equity"] is None


def test_decision_event_query_limits_bot_decision_before_joining_evidence() -> None:
    """Lọc & giới hạn bot_decision trước khi LEFT JOIN shared_signal_evidence."""
    from trading_bot.adapters.database.repositories.live_monitor import _EVENT_QUERIES

    sql = _EVENT_QUERIES["decision"]
    subquery_pos = sql.index("FROM (SELECT")
    join_pos = sql.index("LEFT JOIN shared_signal_evidence")
    window_pos = sql.index("{window}")
    assert subquery_pos < window_pos < join_pos
