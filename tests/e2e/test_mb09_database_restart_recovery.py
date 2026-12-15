"""MB-09: PostgreSQL outage thật khi PAPER runtime đang giữ vị thế, rồi khôi phục an toàn."""

from __future__ import annotations

import time

from tests.e2e.multibot_runtime_harness import ComposeHarness


def test_database_restart_closes_readiness_and_recovers_paper_ledger() -> None:
    """PostgreSQL dừng thật: đóng entry, giữ ledger và khôi phục runtime."""
    harness = ComposeHarness("mb09-db-restart")
    runtime: str | None = None
    try:
        harness.start()
        harness.state = harness.probe("seed", "migrator", variants={"main": "1"})
        harness.probe("genesis")

        seeded = harness.probe("runtime_restart_setup")
        assert seeded["a_fill"]["status"] == "FILLED", seeded
        assert seeded["a1"]["stop"], seeded
        harness.state |= {"a1": seeded["a1"], "b1": seeded["b1"], "a_fill": seeded["a_fill"]}

        workspace_id = harness.state["workspaces"]["main"]["workspace"]
        runtime = harness.run_runtime(
            workspace_id,
            TRADING_BOT_RUNTIME_LEASE_TTL_SECONDS="6",
            TRADING_BOT_RUNTIME_SUPERVISOR_TICK_SECONDS="1",
        )
        ready = harness.wait_health(
            runtime,
            lambda status, body: (
                status == 200
                and body.get("status") == "ready"
                and body.get("paper_accounts", {}).get("ready") == 2
            ),
            timeout=60,
        )
        assert ready["execution_capabilities"]["exchange_execution"] == "disabled", ready
        before = harness.inspect()
        assert before["trades"]["a"] == ["OPEN"], before
        assert before["reservations"]["a"] == [["TRANSFERRED", "OPEN_RISK_RECORDED"]], before

        outage_started = time.monotonic()
        harness.compose("stop", "postgres")
        detection_deadline = outage_started + 20
        outage_health: tuple[int, dict] | None = None
        while time.monotonic() < detection_deadline:
            status, body = harness.health(runtime)
            if (
                status == 503
                and body.get("pending") == ["database"]
                and body.get("paper_runtime_error_code") == "DATABASE_UNAVAILABLE"
            ):
                outage_health = (status, body)
                break
            time.sleep(0.25)
        detected_seconds = time.monotonic() - outage_started
        assert outage_health is not None, outage_health
        assert detected_seconds < 20, (detected_seconds, outage_health)

        recovery_started = time.monotonic()
        harness.compose("start", "postgres", timeout=180)
        recovered = harness.wait_health(
            runtime,
            lambda status, body: (
                status == 200
                and body.get("status") == "ready"
                and body.get("paper_accounts", {}).get("ready") == 2
            ),
            timeout=60,
        )
        recovery_seconds = time.monotonic() - recovery_started
        assert recovery_seconds < 60, recovery_seconds
        assert recovered["execution_capabilities"]["exchange_execution"] == "disabled", recovered

        after = harness.inspect()
        for table in ("intents", "reservations", "trades", "checkpoints"):
            assert after[table] == before[table], {"table": table, "before": before, "after": after}
        assert after["trades"]["a"] == ["OPEN"], after
        assert after["reservations"]["a"] == [["TRANSFERRED", "OPEN_RISK_RECORDED"]], after
        print(
            {
                "database_outage_detected_seconds": round(detected_seconds, 3),
                "runtime_ready_after_restore_seconds": round(recovery_seconds, 3),
                "ledger_unchanged": True,
                "paper_position_and_protection_checkpoint_preserved": True,
            }
        )
    finally:
        if runtime is not None:
            harness.docker("rm", "--force", runtime)
        harness.down()
