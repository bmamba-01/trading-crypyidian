# WP-04F Owner Notification Review Hardening Implementation Plan

> **For agentic workers:** Use this plan task by task. Write each regression test first and confirm it fails before changing production code.

**Goal:** Close review gaps in Owner Telegram notifications: unsafe payload/text sanitization, a legacy non-Owner broadcast path, incomplete multi-workspace worker coverage, legacy retry projection drift, and excess Admin Web access to the delivery ledger and raw event payload.

**Architecture:** Keep one notification consumer scoped to one configured workspace. Make every consumer entry point delegate to the recipient snapshot/per-Owner delivery pipeline. Sanitize event payload strings at the enqueue boundary, protect authoritative envelope fields, let signal-worker start one consumer per explicitly configured notification workspace, and expose delivery state to Admin Web only through a DB-enforced Owner projection.

**Tech Stack:** Python 3.14, Pydantic settings, FastAPI lifespan, SQLAlchemy async, PostgreSQL/RLS, Telegram Bot API adapter, pytest/Compose.

**Spec:** `docs/superpowers/specs/2026-11-26-owner-telegram-notifications-design.md`; review evidence is recorded below and in Itsaplan CRY-488…CRY-493.

## Global Constraints

- Preserve workspace ID from the authenticated/configured process as the authoritative scope; never accept a client-selected notification workspace.
- Every Telegram notification goes through immutable recipient snapshot, ACTIVE Owner + verified/unrevoked binding checks, per-Owner ledger and bounded retry.
- Keep actor reasons sanitized and do not include Telegram IDs, raw approval diffs, credentials, or external links in Owner messages/history.
- Keep the old single-workspace worker setting working when no notification workspace list is configured.
- Write Vietnamese explanations/docs; use English identifiers.
- Do not add Telegram live sends; tests use fake sender and PostgreSQL Compose roles.

## Review Findings and Focus

1. `enqueue_operational_alert()` sanitizes `reason` before merging `extra_payload`; reserved keys can be overwritten and nested string values are not filtered. `sanitize_alert_text()` does not remove external URLs despite the approved design's URL-injection requirement. Test reserved key override, nested secret fields, protocol URLs, `www.` and domain-only links.
2. `OperationalAlertOutboxConsumer.process_once()` remains a legacy broadcast to all verified bindings and can ACK an event before per-Owner snapshots are made. Methods also accept a workspace override different from the consumer's configured workspace. Test non-Owner and inactive bindings, cross-workspace override, retry/dedupe, and event/manifest ordering.
3. App startup configures one `signal_workspace_id` and launches one operational-alert consumer. Test explicit multi-workspace allowlist parsing, one-consumer-per-ID startup/shutdown, independent workspace ticks, and backward compatibility with a single workspace.
4. Legacy CRY-274 displays `outbox_event.attempts/last_error_code`, which becomes stale after per-Owner retries. Project bounded aggregate retry/error data from the recipient ledger, without recipient IDs.
5. Admin Web still has table-level `SELECT` on `owner_notification_delivery`. RLS scopes rows to the current Owner, but unnecessary binding, manifest, lease and error columns remain readable; route history through a narrow projection and revoke direct table access.
6. Owner history reads raw `outbox_event.payload` under Admin Web privileges, then relies on the Python serializer to drop non-allowlisted keys. Move the event field allowlist into a workspace/membership-validated database projection and revoke raw payload access.

## Task 1 — CRY-488: Sanitize payload and Owner message content

**Files:**
- Modify: `src/trading_bot/application/operational_alert_outbox.py`
- Test: `tests/unit/test_cry274_operational_alert_outbox.py`
- Test: `tests/unit/test_owner_notification_producers.py`
- Test: `tests/e2e/test_owner_notification_producers_e2e.py`

- [x] Add failing unit tests for malicious URLs, secret-bearing nested values, extra-payload reserved-key overrides, and valid producer metadata retention.
- [x] Run those tests and confirm the expected unsafe output is the failure.
- [x] Sanitize URL-like values and secret-bearing keys recursively; ensure `workspace_id`, `reason`, and `reason_code` cannot be overridden by `extra_payload`; preserve JSON-safe producer metadata.
- [x] Add an E2E assertion through a real producer DB role and fake sender that stored payload and outgoing message contain no injected external URL/secret and keep the authoritative workspace.
- [x] Run all named unit/E2E files, then Ruff/format/mypy and `git diff --check`.

## Task 2 — CRY-489: Remove legacy recipient/scope bypass

**Files:**
- Modify: `src/trading_bot/application/operational_alert_outbox.py`
- Test: `tests/unit/test_cry274_operational_alert_outbox.py`
- Test: `tests/unit/test_owner_notification_delivery.py`
- Test: `tests/e2e/test_cry274_operational_alert_outbox.py`
- Test: `tests/e2e/test_owner_notification_delivery_e2e.py`
- Test: `tests/e2e/test_owner_notification_workspace_scoped_e2e.py`

- [x] Add failing tests showing `process_once()` can message a verified non-Owner and accepts a caller workspace different from its configured scope.
- [x] Run the tests and confirm the unsafe path is reproduced.
- [x] Replace the legacy sender implementation with a compatibility wrapper over the per-Owner pipeline; reject workspace mismatch before database access; preserve a documented summary contract.
- [x] Assert only Owners receive pushes, each recipient retries independently, no event is ACKed before the immutable manifest is processed, and workspace B cannot be selected by a consumer configured for A.
- [x] Run CRY-274/WP-04F unit and Compose E2E regression, Ruff/format/mypy and `git diff --check`.

## Task 3 — CRY-490: Configure notification consumers for every workspace

**Files:**
- Modify: `src/trading_bot/config/settings.py`
- Modify: `src/trading_bot/app.py`
- Modify: `compose.yaml`
- Modify: `docs/operations/wp07e-workbench-operations-runbook.md`
- Modify: `docs/implementation/04-admin-telegram.md`
- Test: `tests/unit/test_settings.py`
- Test: `tests/unit/test_market_signal_app.py`
- Test: `tests/e2e/test_owner_notification_workspace_scoped_e2e.py`

- [x] Add tests for explicit comma-separated Owner-notification workspace IDs, duplicate/zero/invalid IDs, and fallback to the existing single `signal_workspace_id`.
- [x] Run those tests and confirm invalid cases are not accepted and the fallback is not yet implemented.
- [x] Start one `OperationalAlertOutboxConsumer` and task per configured workspace ID; keep shared sender pacing; expose a plural state list while retaining the existing singular state alias for compatibility; gather/shutdown every task independently.
- [x] Add Compose environment wiring and a Vietnamese runbook with workspace add/remove/reconciliation steps; fail closed for invalid lists.
- [x] Add a startup/lifecycle test and a two-workspace E2E using separate fake senders proving independent events and no cross-recipient delivery.
- [x] Run worker/config/Owner-notification unit and Compose E2E suites, Ruff/format/mypy, `alembic heads` + `alembic check` if migration dependencies are touched, and `git diff --check`.

## Task 4 — CRY-491: Align the legacy alert projection with Owner delivery retries

**Files:**
- Modify: `migrations/versions/o1b2c3d4e5f6_wp04f_legacy_delivery_projection.py`
- Modify: `tests/e2e/probes/cry274_operational_alert_outbox.py`
- Modify: `tests/e2e/test_cry274_operational_alert_outbox.py`
- Test: `tests/unit/test_owner_notification_legacy_projection_migration.py`

- [x] Add migration/probe regressions for retry counts, dead-letter error codes, mixed Owner outcomes, and events with no Owner manifest.
- [x] Confirm the existing legacy display reports stale event-level attempts/errors after Owner-ledger retry.
- [x] Project the total Owner attempts and a stable aggregate error code for manifested events; retain event-level fallback when no manifest exists.
- [x] Keep projection workspace-bound, event-allowlisted, row-security enforced, column-minimal, and free of recipient identity.
- [x] Run migration unit plus CRY-274 PostgreSQL Compose E2E and record exact results.

## Task 5 — CRY-492: Remove direct Admin Web reads from the delivery ledger

**Files:**
- Modify: `migrations/versions/o1b2c3d4e5f6_wp04f_legacy_delivery_projection.py`
- Modify: `src/trading_bot/application/owner_notifications.py`
- Modify: `tests/e2e/test_owner_notification_schema_e2e.py`
- Modify: `tests/unit/test_owner_notification_api.py`
- Test: Owner notification Compose scope/history E2E

- [x] Add failing query-contract and migration ACL tests for direct delivery SELECT and workspace/membership mismatch.
- [x] Route Owner history delivery fields through a `SECURITY DEFINER` projection that validates GUC workspace/membership and active Owner role.
- [x] Revoke Admin Web table/column SELECT on delivery; grant only projection EXECUTE. Grant the projection role only the columns needed by its Owner and CRY-274 projections.
- [x] Assert Owner's own history still shows state/attempts/completion time; direct Admin Web SELECT and cross-Owner/workspace calls return no data or are denied.
- [x] Verify migration upgrade/downgrade preserves evidence and restores the prior ACL; run notification/approval/CRY-274 Compose suites and Alembic checks.

## Task 6 — CRY-493: Project safe Owner event fields without raw payload access

**Files:**
- Modify: `migrations/versions/o1b2c3d4e5f6_wp04f_legacy_delivery_projection.py`
- Modify: `src/trading_bot/application/owner_notifications.py`
- Modify: `tests/e2e/test_owner_notification_schema_e2e.py`
- Test: `tests/unit/test_owner_notification_api.py`
- Test: Owner notification scope/approval Compose E2E

- [x] Add a failing query/ACL test showing the current API reads unapproved payload keys even though the response serializer drops them.
- [x] Add a `SECURITY DEFINER` Owner event projection that checks target workspace/membership against transaction-local GUC and ACTIVE Owner role, returning only metadata and selected text keys.
- [x] Change Owner history/detail to use the projection and revoke direct `outbox_event.payload` SELECT from Admin Web; retain Python sanitization as defense-in-depth.
- [x] Verify non-Owner, missing GUC, wrong workspace, and wrong membership return no event; verify safe fields remain available and payload secrets/chat IDs never leave projection/API.
- [x] Run Compose role/RLS E2E, migration downgrade/upgrade checks, all notification/approval/CRY-274 regressions, Ruff/format/mypy and diff-check.

## Completion Evidence

- [x] Update `docs/implementation/implementation-memory.md` with the review findings, root causes, changes, exact commands/results and remaining topology limitations. No Telegram `sendMessage` size/format contract changed, so no new API source check was needed.
- [x] Read back the new memory section and compare it with the diff and test output.
- [x] Review business, technical, privacy and authorization boundaries; six actionable gaps became CRY-488…CRY-493 and were implemented. Remaining real-Telegram canary is an environment/authorization gate, not an unimplemented code path.
- [x] Leave CRY-488…CRY-493 and parent CRY-478 in completed state after all test and documentation gates passed; no commit was made per Itsaplan workflow.

## Final Verification — 2026-12-02

- Relevant unit/regression batch: **271 passed, 9 warnings, 0 skipped in 35.20s**.
- Integrated PostgreSQL Compose + Playwright batch (13 E2E modules): **16 passed, 0 skipped in 298.58s**. Schema E2E includes migration upgrade, downgrade/re-upgrade and `alembic check`.
- `uv run ruff check src tests scripts migrations`: passed.
- `uv run ruff format --check src tests scripts migrations`: **1677 files already formatted**.
- Targeted `uv run mypy` for 8 changed production modules: passed.
- `uv run alembic heads`: sole head `o1b2c3d4e5f6`.
- `git diff --check`: passed.
- Remaining limitation: all Telegram sends used fake senders; no external message was sent. Workspace discovery remains an explicit deployment allowlist, documented for operations.
