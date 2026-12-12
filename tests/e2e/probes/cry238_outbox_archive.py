"""Probe PostgreSQL CRY-238 với role seed, runtime và report-reader thật."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import select, text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from trading_bot.adapters.database.models import (
    ConsumerReceipt,
    OutboxEvent,
    RoleBinding,
    UserAccount,
    UserMembership,
    Workspace,
)
from trading_bot.adapters.database.repositories.live_monitor import LiveMonitorRepository
from trading_bot.adapters.database.repositories.operational_telemetry import (
    OperationalTelemetryRepository,
)
from trading_bot.application.outbox import OutboxRepository
from trading_bot.application.outbox_archive import ArchiveOnlyOutboxConsumer

PHASE = os.environ["CRY238_PHASE"]
STATE = json.loads(os.environ["CRY238_STATE"])


def _sessions() -> async_sessionmaker:
    password = Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]).read_text().strip()
    url = URL.create(
        "postgresql+psycopg",
        username=os.environ["TRADING_BOT_DATABASE_USER"],
        password=password,
        host=os.environ.get("TRADING_BOT_DATABASE_HOST", "postgres"),
        database=os.environ.get("TRADING_BOT_DATABASE_NAME", "crypidian"),
    )
    engine = create_async_engine(url)
    return async_sessionmaker(engine, expire_on_commit=False)


def _uuid(key: str) -> UUID:
    return UUID(STATE[key])


def _event(
    *,
    event_id: UUID,
    workspace_id: UUID,
    event_type: str,
    now: datetime,
    status: str = "PENDING",
    attempts: int = 0,
    lease_expires_at: datetime | None = None,
) -> OutboxEvent:
    return OutboxEvent(
        id=event_id,
        workspace_id=workspace_id,
        event_type=event_type,
        aggregate_type="cry238_fixture",
        aggregate_id=uuid4(),
        occurred_at=now,
        correlation_id=uuid4(),
        idempotency_key=f"cry238:{event_id}",
        schema_version=1,
        payload={"fixture": "synthetic"},
        status=status,
        attempts=attempts,
        available_at=now - timedelta(seconds=1),
        lease_owner="expired-test-worker" if lease_expires_at else None,
        lease_expires_at=lease_expires_at,
    )


async def _seed() -> dict[str, object]:
    sessions = _sessions()
    workspace_id = _uuid("workspace_id")
    other_workspace_id = _uuid("other_workspace_id")
    user_id = _uuid("user_id")
    async with sessions() as session, session.begin():
        await session.execute(
            text("SELECT set_config('app.workspace_id', :workspace_id, true)"),
            {"workspace_id": str(workspace_id)},
        )
        session.add_all(
            [
                Workspace(
                    id=workspace_id,
                    name="CRY-238 Workspace A",
                    slug=f"cry238-a-{workspace_id.hex[:10]}",
                    mode="PAPER",
                ),
                Workspace(
                    id=other_workspace_id,
                    name="CRY-238 Workspace B",
                    slug=f"cry238-b-{other_workspace_id.hex[:10]}",
                    mode="PAPER",
                ),
                UserAccount(
                    id=user_id,
                    email_normalized=f"cry238-{workspace_id.hex[:10]}@example.invalid",
                    password_hash="unused-test-hash",
                    status="ACTIVE",
                ),
            ]
        )
    return {"seeded": True}


async def _seed_owner_membership() -> dict[str, object]:
    sessions = _sessions()
    workspace_id = _uuid("workspace_id")
    membership_id = _uuid("membership_id")
    async with sessions() as session, session.begin():
        await session.execute(
            text(
                "SELECT set_config('app.workspace_id', :workspace_id, true), "
                "set_config('app.membership_id', :membership_id, true)"
            ),
            {
                "workspace_id": str(workspace_id),
                "membership_id": str(membership_id),
            },
        )
        session.add(
            UserMembership(
                id=membership_id,
                workspace_id=workspace_id,
                user_id=_uuid("user_id"),
                status="ACTIVE",
            )
        )
        await session.flush()
        session.add(
            RoleBinding(
                workspace_id=workspace_id,
                membership_id=membership_id,
                role="owner",
            )
        )
    return {"owner_membership_seeded": True}


async def _seed_workspace_events(*, foreign_workspace: bool = False) -> dict[str, object]:
    sessions = _sessions()
    workspace_id = _uuid("other_workspace_id" if foreign_workspace else "workspace_id")
    now = datetime.now(UTC)
    if foreign_workspace:
        events = [
            _event(
                event_id=_uuid("other_event_id"),
                workspace_id=workspace_id,
                event_type="paper.trade.closed",
                now=now,
            )
        ]
    else:
        events = [
            _event(
                event_id=_uuid("delivered_event_id"),
                workspace_id=workspace_id,
                event_type="paper.trade.closed",
                now=now,
            ),
            _event(
                event_id=_uuid("retry_event_id"),
                workspace_id=workspace_id,
                event_type="paper.position.transition",
                now=now,
            ),
            _event(
                event_id=_uuid("dead_event_id"),
                workspace_id=workspace_id,
                event_type="paper.order_intent.expired",
                now=now,
                status="PROCESSING",
                attempts=8,
                lease_expires_at=now - timedelta(seconds=1),
            ),
            _event(
                event_id=_uuid("unknown_event_id"),
                workspace_id=workspace_id,
                event_type="future.unreviewed.event.v9",
                now=now,
            ),
        ]
    async with sessions() as session, session.begin():
        await session.execute(
            text("SELECT set_config('app.workspace_id', :workspace_id, true)"),
            {"workspace_id": str(workspace_id)},
        )
        session.add_all(events)
    return {"events_seeded": True, "workspace_id": str(workspace_id)}


async def _runtime() -> dict[str, object]:
    sessions = _sessions()
    workspace_id = _uuid("workspace_id")
    retry_event_id = _uuid("retry_event_id")
    now = datetime.now(UTC)
    original_acknowledge = OutboxRepository.acknowledge
    failed_once = False

    async def fail_once(self: OutboxRepository, **kwargs: object) -> bool:
        nonlocal failed_once
        if kwargs["event_id"] == retry_event_id and not failed_once:
            failed_once = True
            raise TimeoutError("Synthetic receipt write failure")
        return await original_acknowledge(self, **kwargs)

    OutboxRepository.acknowledge = fail_once  # type: ignore[method-assign]
    moments = [now]
    try:
        consumer = ArchiveOnlyOutboxConsumer(
            sessions,
            workspace_id=workspace_id,
            worker_id=f"cry238-runtime-{uuid4().hex[:12]}",
            clock=lambda: moments[0],
        )
        first = await consumer.process_once()
        moments[0] = now + timedelta(seconds=2)
        second = await consumer.process_once()
    finally:
        OutboxRepository.acknowledge = original_acknowledge  # type: ignore[method-assign]

    async with sessions() as session, session.begin():
        await session.execute(
            text("SELECT set_config('app.workspace_id', :workspace_id, true)"),
            {"workspace_id": str(workspace_id)},
        )
        breaker_lag = await OperationalTelemetryRepository(session)._load_outbox_lag_seconds(
            workspace_id=workspace_id, as_of=datetime.now(UTC)
        )
        local_ids = [
            _uuid("delivered_event_id"),
            retry_event_id,
            _uuid("dead_event_id"),
            _uuid("unknown_event_id"),
        ]
        rows = await session.scalars(select(OutboxEvent).where(OutboxEvent.id.in_(local_ids)))
        statuses = {str(row.id): (row.status, row.attempts) for row in rows.all()}
        foreign = await session.scalar(
            select(OutboxEvent.id).where(OutboxEvent.id == _uuid("other_event_id"))
        )
        receipts = await session.scalars(
            select(ConsumerReceipt.outbox_event_id).where(
                ConsumerReceipt.workspace_id == workspace_id
            )
        )
        receipt_ids = {str(value) for value in receipts.all()}

    return {
        "first": {
            "claimed": first.claimed,
            "archived": first.archived,
            "retried": first.retried,
            "dead_lettered": first.dead_lettered,
        },
        "second": {
            "claimed": second.claimed,
            "archived": second.archived,
            "receipts_created": second.receipts_created,
        },
        "statuses": statuses,
        "receipt_ids": sorted(receipt_ids),
        "foreign_event_hidden": foreign is None,
        "breaker_lag_seconds": breaker_lag,
    }


async def _telemetry() -> dict[str, object]:
    sessions = _sessions()
    workspace_id = _uuid("workspace_id")
    async with sessions() as session, session.begin():
        await session.execute(
            text("SELECT set_config('app.workspace_id', :workspace_id, true)"),
            {"workspace_id": str(workspace_id)},
        )
        await session.execute(
            text("SELECT set_config('app.membership_id', :membership_id, true)"),
            {"membership_id": str(_uuid("membership_id"))},
        )
        stats = await LiveMonitorRepository(session).outbox_stats(workspace_id=workspace_id)
        denied = False
        try:
            async with session.begin_nested():
                await session.execute(
                    text(
                        "SELECT * FROM public.wp01e_outbox_telemetry("
                        ":workspace_id, ARRAY[]::text[])"
                    ),
                    {"workspace_id": _uuid("other_workspace_id")},
                )
        except Exception:
            denied = True
    return {"stats": stats, "cross_workspace_denied": denied}


async def _acl() -> dict[str, object]:
    sessions = _sessions()
    async with sessions() as session, session.begin():
        row = (
            (
                await session.execute(
                    text(
                        "SELECT "
                        "has_function_privilege('crypidian_admin_web', "
                        "'public.wp01e_outbox_telemetry(uuid,text[])', 'EXECUTE') AS admin_exec, "
                        "has_function_privilege('crypidian_admin_report_reader', "
                        "'public.wp01e_outbox_telemetry(uuid,text[])', 'EXECUTE') AS reader_exec, "
                        "has_column_privilege('crypidian_outbox_telemetry_owner', "
                        "'public.outbox_event', 'attempts', 'SELECT') AS telemetry_attempts, "
                        "has_column_privilege('crypidian_outbox_telemetry_owner', "
                        "'public.outbox_event', 'payload', 'SELECT') AS telemetry_payload, "
                        "(SELECT prosecdef FROM pg_proc WHERE oid = "
                        "'public.wp01e_outbox_telemetry(uuid,text[])'::regprocedure) AS definer, "
                        "(SELECT pg_get_userbyid(proowner) FROM pg_proc WHERE oid = "
                        "'public.wp01e_outbox_telemetry(uuid,text[])'::regprocedure) AS owner"
                    )
                )
            )
            .mappings()
            .one()
        )
    return dict(row)


async def _run() -> dict[str, object]:
    if PHASE == "seed":
        return await _seed()
    if PHASE == "seed_owner_membership":
        return await _seed_owner_membership()
    if PHASE == "seed_workspace_events":
        return await _seed_workspace_events()
    if PHASE == "seed_foreign_workspace_event":
        return await _seed_workspace_events(foreign_workspace=True)
    if PHASE == "runtime":
        return await _runtime()
    if PHASE == "telemetry":
        return await _telemetry()
    if PHASE == "acl":
        return await _acl()
    raise ValueError("Phase E2E không hợp lệ")


print(json.dumps(asyncio.run(_run()), default=str))
