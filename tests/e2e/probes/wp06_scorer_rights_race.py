"""Probe khóa source và rights gate khi policy bị thu hồi giữa hai bước scorer."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

sys.path.insert(0, "/e2e-tests/e2e/probes")
import wp06_scorer_job_source_scope_qa as scorer_qa_probe  # noqa: E402

from trading_bot.adapters.database.repositories.source_registry import (  # noqa: E402
    SourceRegistryRepository,
)
from trading_bot.domain.research.license_scope import SourceLicenseScope  # noqa: E402
from trading_bot.domain.research.source_policy import (  # noqa: E402
    SourcePolicyState,
    SourceUsePurpose,
)
from trading_bot.domain.research.source_registry import (  # noqa: E402
    SourceBudget,
    SourceRegistryEntry,
)

_SOURCE_ID = "BINANCE_USDM_REST"
_DENIAL = "WP06_SCORER_JOB_SOURCE_RIGHTS_DENIED"
_EVIDENCE_REF = "https://fixture.invalid/synthetic-scope-only"


def _valid_synthetic_scope(bar_open: datetime) -> SourceLicenseScope:
    return SourceLicenseScope(
        source_id=_SOURCE_ID,
        provider=_SOURCE_ID,
        product="USDM_FUTURES",
        venue="BINANCE",
        contract="PERPETUAL",
        symbols=("BTCUSDT",),
        intervals=("1h",),
        data_start=bar_open - timedelta(days=30),
        data_end=bar_open + timedelta(days=30),
        allowed_purposes=(SourceUsePurpose.PAPER_DEMO,),
        allowed_outputs=("paper_inference",),
        derived_use=("paper_inference",),
        max_retention_days=None,
        attribution="Fixture tổng hợp chỉ dùng để kiểm thử race, không phải quyền dữ liệu.",
    )


def _call_scope_gate(
    engine,
    *,
    workspace_id,
    bot_id,
    job_id,
    require_feature_snapshot: bool,
) -> str:
    with engine.connect() as connection, connection.begin():
        connection.execute(text("SET LOCAL ROLE crypidian_scorer_deployment_rights_reader"))
        connection.execute(
            text("SELECT set_config('app.workspace_id', :value, true)"),
            {"value": str(workspace_id)},
        )
        connection.execute(
            text("SELECT set_config('app.bot_id', :value, true)"),
            {"value": str(bot_id)},
        )
        return str(
            connection.scalar(
                text(
                    "SELECT public.wp06_check_scorer_job_source_scope("
                    "CAST(:workspace_id AS uuid),CAST(:job_id AS uuid),:require_snapshot)"
                ),
                {
                    "workspace_id": str(workspace_id),
                    "job_id": str(job_id),
                    "require_snapshot": require_feature_snapshot,
                },
            )
        )


def _revoke_synthetic_policy(
    workspace_id: UUID,
    writer_ready: Event,
    release_writer: Event,
    writer_state: dict[str, object],
) -> None:
    async_url = URL.create(
        "postgresql+psycopg",
        username=os.environ["TRADING_BOT_DATABASE_USER"],
        password=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]).read_text().strip(),
        host=os.environ.get("TRADING_BOT_DATABASE_HOST", "postgres"),
        database=os.environ.get("TRADING_BOT_DATABASE_NAME", "crypidian"),
    )
    async_engine = create_async_engine(
        async_url,
        connect_args={"options": "-c role=crypidian_admin_web"},
    )
    sessions = async_sessionmaker(async_engine, expire_on_commit=False)

    async def append_revocation() -> None:
        async with sessions() as session, session.begin():
            writer_state["pid"] = int(
                await session.scalar(text("SELECT pg_catalog.pg_backend_pid()"))
            )
            await session.execute(
                text("SELECT set_config('app.workspace_id', :workspace_id, true)"),
                {"workspace_id": str(workspace_id)},
            )
            await session.execute(
                text(
                    "SELECT pg_catalog.pg_advisory_xact_lock("
                    "pg_catalog.hashtextextended(:lock_key, 0))"
                ),
                {"lock_key": f"research-source:{workspace_id}:{_SOURCE_ID}"},
            )
            writer_ready.set()
            if not release_writer.wait(timeout=20):
                raise TimeoutError("Hết thời gian chờ rights recheck khóa source.")

            repository = SourceRegistryRepository(session)
            current = await repository.get_entry(workspace_id=workspace_id, source_id=_SOURCE_ID)
            if current is None:
                raise AssertionError("Không tìm thấy synthetic source policy để thu hồi.")
            revoked_at = await session.scalar(text("SELECT clock_timestamp()"))
            assert isinstance(revoked_at, datetime)
            revoked = current.transition(
                policy_id=f"{_SOURCE_ID}:policy:synthetic-race-revoked",
                state=SourcePolicyState.REVOKED,
                actor_id="synthetic-e2e-reviewer",
                at=revoked_at,
                reason="Thu hồi fixture tổng hợp để kiểm thử rights race.",
            )
            await repository.append_revision(
                workspace_id=workspace_id,
                revision=revoked.current,
            )
            writer_state["sequence"] = revoked.current.sequence

    try:
        asyncio.run(append_revocation())
    finally:
        asyncio.run(async_engine.dispose())


def _source_lock_waited(engine, gate_pid: int, writer_pid: int) -> bool:
    deadline = monotonic() + 12
    while monotonic() < deadline:
        with engine.connect() as connection:
            blockers = connection.scalar(
                text("SELECT pg_catalog.pg_blocking_pids(:gate_pid)"),
                {"gate_pid": gate_pid},
            )
        if writer_pid in (blockers or []):
            return True
        sleep(0.05)
    return False


def _runtime_write_counts(engine, workspace_id, job_id) -> tuple[int, ...]:
    with engine.connect() as connection:
        return tuple(
            int(
                connection.scalar(text(query), {"workspace_id": workspace_id, "job_id": job_id})
                or 0
            )
            for query in (
                "SELECT count(*) FROM public.bot_decision_job_source_rights_auth "
                "WHERE workspace_id=:workspace_id AND job_id=:job_id",
                "SELECT count(*) FROM public.feature_snapshot WHERE workspace_id=:workspace_id",
                "SELECT count(*) FROM public.bot_decision "
                "WHERE workspace_id=:workspace_id AND job_id=:job_id",
                "SELECT count(*) FROM public.learning_score_event WHERE workspace_id=:workspace_id",
                "SELECT count(*) FROM public.bot_decision_source_rights_receipt "
                "WHERE workspace_id=:workspace_id AND job_id=:job_id",
            )
        )


def _seed_eligible_synthetic_policy(engine, workspace_id: UUID, scope: SourceLicenseScope) -> None:
    """Tạo policy tổng hợp qua lifecycle thật, không giả entitlement dữ liệu."""
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO public.workspace (id,name,slug,mode,status) "
                "VALUES (:id,'Scorer rights race E2E',:slug,'PAPER','ACTIVE')"
            ),
            {"id": workspace_id, "slug": f"wp06-rights-race-{workspace_id.hex}"},
        )
    async_url = URL.create(
        "postgresql+psycopg",
        username=os.environ["TRADING_BOT_DATABASE_USER"],
        password=Path(os.environ["TRADING_BOT_DATABASE_PASSWORD_FILE"]).read_text().strip(),
        host=os.environ.get("TRADING_BOT_DATABASE_HOST", "postgres"),
        database=os.environ.get("TRADING_BOT_DATABASE_NAME", "crypidian"),
    )
    async_engine = create_async_engine(async_url)
    sessions = async_sessionmaker(async_engine, expire_on_commit=False)

    async def append_policy() -> None:
        from source_license_fixture import (
            append_fixture_license_evidence,
            consume_rights_events,
            pending_license_kwargs,
            verified_license_kwargs,
        )

        async with sessions() as session, session.begin():
            await session.execute(
                text("SELECT set_config('app.workspace_id', :workspace_id, true)"),
                {"workspace_id": str(workspace_id)},
            )
            repository = SourceRegistryRepository(session)
            now = await repository.database_clock(workspace_id=workspace_id)
            entry = SourceRegistryEntry.discover(
                source_id=_SOURCE_ID,
                publisher="Synthetic E2E fixture",
                endpoint_url="https://fixture.invalid/source-rights-test",
                access_method="REST",
                auth_scope="synthetic-test-only",
                budget=SourceBudget(
                    window=timedelta(hours=1),
                    max_requests=1,
                    max_bytes=1024,
                    max_cost=Decimal(0),
                    cost_unit="USD",
                ),
                actor_id="synthetic-e2e-reviewer",
                at=now - timedelta(minutes=3),
                reason="Fixture tổng hợp chỉ dùng để kiểm thử race.",
            )
            scoped_entry = entry.transition(
                policy_id=f"{_SOURCE_ID}:synthetic-race-pending",
                state=SourcePolicyState.RIGHTS_PENDING,
                actor_id="synthetic-e2e-reviewer",
                at=now - timedelta(minutes=2),
                reason="Tạo policy tổng hợp qua lifecycle repository.",
                **pending_license_kwargs(scope, _EVIDENCE_REF),
            ).transition(
                policy_id=f"{_SOURCE_ID}:synthetic-race-verified",
                state=SourcePolicyState.VERIFIED,
                actor_id="synthetic-e2e-reviewer",
                at=now - timedelta(minutes=1),
                reason="Chỉ cho phép kiểm thử kỹ thuật trong database tạm.",
                allowed_purposes=frozenset({SourceUsePurpose.PAPER_DEMO}),
                reviewed_at=now - timedelta(minutes=1),
                valid_until=now + timedelta(days=1),
                approved_by="synthetic-e2e-approver",
                **verified_license_kwargs(scope, _EVIDENCE_REF, uuid4()),
            )

        for revision in scoped_entry.revisions:
            async with sessions() as session, session.begin():
                await session.execute(
                    text("SELECT set_config('app.workspace_id', :workspace_id, true)"),
                    {"workspace_id": str(workspace_id)},
                )
                repository = SourceRegistryRepository(session)
                await append_fixture_license_evidence(
                    session, workspace_id=workspace_id, revision=revision
                )
                await repository.append_revision(workspace_id=workspace_id, revision=revision)
            async with sessions() as session, session.begin():
                await session.execute(
                    text("SELECT set_config('app.workspace_id', :workspace_id, true)"),
                    {"workspace_id": str(workspace_id)},
                )
                await SourceRegistryRepository(session).finalize_policy(
                    workspace_id=workspace_id,
                    source_id=_SOURCE_ID,
                    policy_id=revision.policy.policy_id,
                )
        await consume_rights_events(sessions, workspace_id=workspace_id)

    try:
        asyncio.run(append_policy())
    finally:
        asyncio.run(async_engine.dispose())


def _assert_source_gate_digest_patterns(engine) -> None:
    """Khẳng định migration giữ nguyên độ dài SHA-256 trong hàm PostgreSQL."""
    with engine.connect() as connection:
        definition = str(
            connection.scalar(
                text(
                    "SELECT pg_catalog.pg_get_functiondef("
                    "'public.wp06_check_scorer_job_source_scope(uuid,uuid,boolean)'::regprocedure)"
                )
            )
        )
    assert "policy_row.license_digest !~ '^[0-9a-f]64$'" not in definition
    assert "policy_row.license_scope_hash !~ '^[0-9a-f]64$'" not in definition
    assert "pg_catalog.length(policy_row.license_digest) <> 64" in definition
    assert "policy_row.license_digest !~ '^[0-9a-f]+$'" in definition
    assert "pg_catalog.length(policy_row.license_scope_hash) <> 64" in definition
    assert "policy_row.license_scope_hash !~ '^[0-9a-f]+$'" in definition


def main() -> None:
    engine = scorer_qa_probe._engine()
    writer_ready = Event()
    release_writer = Event()
    writer_state: dict[str, object] = {}
    writer_thread: Thread | None = None
    try:
        _assert_source_gate_digest_patterns(engine)
        workspace_id, bot_id, job_id = scorer_qa_probe._seed_pending_job(
            engine, source="BINANCE_USDM"
        )
        with engine.connect() as connection:
            bar_open = connection.scalar(
                text(
                    "SELECT bar.open_time FROM public.market_bar AS bar "
                    "JOIN public.bot_decision_job_source_bar AS staged "
                    "ON staged.workspace_id=bar.workspace_id AND staged.market_bar_id=bar.id "
                    "WHERE staged.workspace_id=:workspace_id AND staged.job_id=:job_id"
                ),
                {"workspace_id": workspace_id, "job_id": job_id},
            )
        assert isinstance(bar_open, datetime)
        _seed_eligible_synthetic_policy(engine, workspace_id, _valid_synthetic_scope(bar_open))

        preflight_fingerprint = _call_scope_gate(
            engine,
            workspace_id=workspace_id,
            bot_id=bot_id,
            job_id=job_id,
            require_feature_snapshot=False,
        )
        assert len(preflight_fingerprint) == 64
        assert all(value == 0 for value in _runtime_write_counts(engine, workspace_id, job_id))

        def run_revocation() -> None:
            try:
                _revoke_synthetic_policy(workspace_id, writer_ready, release_writer, writer_state)
            except Exception as error:  # pragma: no cover - surfaced on the controlling thread
                writer_state["error"] = error
            finally:
                writer_ready.set()

        writer_thread = Thread(target=run_revocation, name="source-policy-revoker", daemon=True)
        writer_thread.start()
        if not writer_ready.wait(timeout=10):
            raise AssertionError("Synthetic source-policy writer không khởi tạo được.")
        if "error" in writer_state:
            raise AssertionError(
                f"Synthetic source-policy writer lỗi: {writer_state['error']!r}"
            ) from writer_state["error"]
        writer_pid = int(writer_state["pid"])

        gate_ready = Event()
        gate_state: dict[str, object] = {}

        def run_rights_recheck() -> None:
            try:
                with engine.connect() as connection, connection.begin():
                    connection.execute(
                        text("SET LOCAL ROLE crypidian_scorer_deployment_rights_reader")
                    )
                    connection.execute(
                        text("SELECT set_config('app.workspace_id', :value, true)"),
                        {"value": str(workspace_id)},
                    )
                    connection.execute(
                        text("SELECT set_config('app.bot_id', :value, true)"),
                        {"value": str(bot_id)},
                    )
                    gate_state["pid"] = int(
                        connection.scalar(text("SELECT pg_catalog.pg_backend_pid()"))
                    )
                    gate_ready.set()
                    gate_state["fingerprint"] = connection.scalar(
                        text(
                            "SELECT public.wp06_check_scorer_job_source_scope("
                            "CAST(:workspace_id AS uuid),CAST(:job_id AS uuid),false)"
                        ),
                        {"workspace_id": str(workspace_id), "job_id": str(job_id)},
                    )
            except DBAPIError as error:
                diagnostic = getattr(error.orig, "diag", None)
                gate_state["marker"] = getattr(diagnostic, "message_primary", None)
                gate_state["error"] = error
            except Exception as error:  # pragma: no cover - surfaced on the controlling thread
                gate_state["error"] = error
            finally:
                gate_ready.set()

        gate_thread = Thread(
            target=run_rights_recheck,
            name="scorer-source-rights-recheck",
            daemon=True,
        )
        gate_thread.start()
        if not gate_ready.wait(timeout=10):
            raise AssertionError("Scorer rights recheck không khởi tạo được.")
        gate_pid = int(gate_state["pid"])
        waited_for_writer = _source_lock_waited(engine, gate_pid, writer_pid)
        release_writer.set()
        writer_thread.join(timeout=15)
        if writer_thread.is_alive():
            raise AssertionError("Source-policy writer chưa hoàn tất append revision thu hồi.")
        if "error" in writer_state:
            raise AssertionError(
                f"Source-policy revoke thất bại: {writer_state['error']!r}"
            ) from writer_state["error"]
        gate_thread.join(timeout=15)
        if gate_thread.is_alive():
            raise AssertionError(
                "Scorer rights recheck không hoàn tất sau khi rights writer nhả khóa."
            )
        if "error" in gate_state and gate_state.get("marker") != _DENIAL:
            error = gate_state["error"]
            raise AssertionError(f"Scorer rights recheck lỗi ngoài dự kiến: {error!r}") from error

        no_runtime_writes = all(
            value == 0 for value in _runtime_write_counts(engine, workspace_id, job_id)
        )
        outcome = {
            "synthetic_fixture_only": True,
            "not_entitlement_evidence": True,
            "preflight_returned_fingerprint": len(preflight_fingerprint) == 64,
            "rights_gate_waited_for_policy_writer": waited_for_writer,
            "rights_gate_denied_after_revoke": gate_state.get("marker") == _DENIAL,
            "no_scorer_runtime_writes": no_runtime_writes,
        }
        if not all(outcome.values()):
            raise AssertionError(f"Scorer rights race không fail-closed: {outcome}")
        print(json.dumps(outcome, sort_keys=True))
    finally:
        release_writer.set()
        if writer_thread is not None and writer_thread.is_alive():
            writer_thread.join(timeout=5)
        engine.dispose()


if __name__ == "__main__":
    main()
