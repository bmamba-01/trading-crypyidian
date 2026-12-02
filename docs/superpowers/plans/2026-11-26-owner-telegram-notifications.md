# Owner Telegram Notifications Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development` (recommended) or `superpowers:executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Gửi thông báo Telegram workspace-scoped cho mọi Owner đang hoạt động đã liên kết Telegram, đồng thời cung cấp lịch sử và chi tiết sự kiện trong Admin Web.

**Architecture:** Mở rộng CRY-274 operational outbox. Thêm snapshot người nhận theo event kể cả khi snapshot rỗng, ledger delivery riêng cho từng Owner, retry at-least-once có trạng thái rõ khi kết quả Telegram không chắc chắn, và event producers cho runtime/cấu hình/strategy/approval. Admin history và detail đọc theo workspace từ session, Owner-only, deep link quay lại đúng sự kiện sau login.

**Tech Stack:** Python 3.14, FastAPI, SQLAlchemy async, Alembic, PostgreSQL/RLS, Jinja, pytest, Docker Compose, Playwright.

**Spec:** [Thiết kế đã duyệt](../specs/2026-11-26-owner-telegram-notifications-design.md)

## Global Constraints

- Mỗi event chỉ gửi đến Owner `ACTIVE` có binding Telegram đã xác minh, chưa revoke và thuộc cùng workspace.
- Snapshot recipient chỉ được tạo một lần ở fan-out đầu tiên; phải có marker kể cả khi recipient count bằng 0. Retry không thêm Owner liên kết sau snapshot.
- Trước mỗi lần gửi phải kiểm tra lại binding, membership và Owner role; hủy delivery pending nếu không còn đủ điều kiện.
- Telegram delivery là at-least-once; `TELEGRAM_OUTCOME_UNKNOWN` có thể retry và gửi trùng hiếm gặp. Không tuyên bố exactly-once; message có mã event ổn định.
- Trang history/detail Owner-only, lấy `workspace_id` từ identity/session, không tiết lộ event ngoài workspace; list mặc định 20, page size tối đa 100.
- Notification chỉ đọc; không thêm lệnh approve/reject/pause/resume/flatten vào Telegram. Không gửi raw payload, secret, token, PnL, số dư hay Telegram ID.
- Push approval `requested/approved/rejected/stale/consumed`; `cancelled/expired` vẫn có trong history nhưng không push.
- Mọi event chỉ được enqueue cùng transaction với thay đổi nghiệp vụ thực sự; no-op, draft, retry nội bộ, heartbeat, signal/trade/fill không tạo notification.
- Migration upgrade giữ nguyên CRY-274 history; downgrade fail-closed khi snapshot/delivery evidence tồn tại và không được xóa notification để ép hạ schema.
- Mọi ticket dùng fake Telegram transport, test trước code, gồm unit + Compose E2E; ticket schema/UI có migration/Playwright gate phù hợp. Không kết nối Binance hoặc Telegram production.
- Trước commit, chạy test unit/E2E/migration liên quan không skip, ghi command/kết quả vào memory rồi đọc lại memory. Không push vào upstream Freqtrade.

## Review Focus

1. **Workspace isolation:** event A không thể tạo recipient/delivery hoặc hiển thị trong history workspace B; test hai workspace với Owner đã bind ở cả hai.
2. **Recipient timing:** snapshot đầu tiên rỗng vẫn khóa recipient set; binding mới hoặc role mới không nhận ngược event cũ; revoked binding bị hủy trước send.
3. **Partial delivery và retry:** một Owner lỗi không làm gửi lại Owner đã `SENT`; outcome không rõ ghi `TELEGRAM_OUTCOME_UNKNOWN` và có thể tạo duplicate khi retry.
4. **Deep-link/login boundary:** người chưa login quay về đúng notification; user không phải Owner hoặc Owner workspace khác không đọc được event qua ID đoán được.
5. **Producer semantics:** chỉ trạng thái có hiệu lực tạo event/outbox; `cancelled/expired` approval ở history nhưng không được đưa vào Telegram send allowlist.

## Bản đồ file và giao diện

- `src/trading_bot/adapters/database/models/telegram_entities.py`: SQLAlchemy models cho snapshot mỗi event và delivery mỗi binding.
- `migrations/versions/<new_revision>_cry4f_owner_notifications.py`: migration mới nối một head hiện hành; RLS, composite FK, constraints và grants theo quy ước migration đang có.
- `src/trading_bot/application/operational_alert_outbox.py`: giữ producer API `enqueue_operational_alert(...)` và formatter tiếng Việt; consumer chuyển sang xử lý delivery từng recipient.
- `src/trading_bot/admin/settings_service.py`, `src/trading_bot/admin/risk_appetite_service.py`, `src/trading_bot/admin/strategy_release_service.py`, `src/trading_bot/application/bot_operations.py`, `bot_runtime_control.py`, `flatten_all.py`, `account_activity_guard.py`, `learning_incident_entry_hold.py`: event producers; chỉ nối nhánh mutation có hiệu lực.
- SEC-21 source khi được triển khai: `src/trading_bot/admin/approval_service.py` và các adapter/settings/runtime ở Tasks CRY-471…CRY-476; approval events phải enqueue cùng transaction lifecycle/consume.
- `src/trading_bot/application/owner_notifications.py` và `src/trading_bot/admin/owner_notifications_router.py`: scoped read service, JSON API và HTML route dùng `AdminHTMLRoute`.
- `src/trading_bot/app.py`, `src/trading_bot/templates/admin/telegram_bindings.html`, `src/trading_bot/templates/admin/notifications.html`, `notification_detail.html`, `src/trading_bot/templates/admin/base.html`: router registration, Telegram settings link, history/detail và navigation.
- Unit tests dùng `tests/unit/test_owner_notification_*.py`; Compose tests dùng `tests/e2e/test_owner_notification_*_e2e.py`; browser test dùng `tests/e2e/test_owner_notifications_playwright.py`.

## Ticket map và thứ tự

| Task | WBS ref | Deliverable |
| --- | --- | --- |
| 1 | CRY-479 / WP-04F/Task1 | Snapshot manifest, per-recipient delivery ledger, RLS/grants và migration |
| 2 | CRY-480 / WP-04F/Task2 | Recipient fan-out, delivery worker, retry/status at-least-once |
| 3 | CRY-481 / WP-04F/Task3 | Producer events cho runtime, settings/risk và strategy |
| 4 | CRY-482 / WP-04F/Task4 | Approval lifecycle events tích hợp SEC-21 |
| 5 | CRY-483 / WP-04F/Task5 | Owner-only workspace-scoped query/API |
| 6 | CRY-484 / WP-04F/Task6 | Admin notification history/detail, pagination và deep link |
| 7 | CRY-485 / WP-04F/Task7 | Cross-module acceptance, migration upgrade/fresh, operator docs |

Epic: **CRY-478** `[WP-04F] Thông báo Telegram workspace-scoped cho Owner` dưới CRY-4/Plan 04. Epic và 7 task con ở Backlog, chưa gán người thực hiện để contributor nhận độc lập. Task4 liên kết blocker tới SEC-21 CRY-471/472/473/474/476; CRY-478 liên kết relates tới CRY-110, CRY-274 và CRY-140.

Task1 → Task2 → Tasks3/4; Task1 → Task5 → Task6; Task7 chờ Tasks1–6. Task4 còn phụ thuộc SEC-21 service/API và mutation integration tickets CRY-471, CRY-472, CRY-473, CRY-474, CRY-476. Task3 và Task4 có thể triển khai song song sau Task2; Task5 có thể song song với Task2/3/4 sau Task1. Quan hệ `blocks`/`blocked_by` đã phản chiếu trên Itsaplan.

### Task 1: Snapshot manifest, delivery schema và quyền DB

**Files:**
- Modify: `src/trading_bot/adapters/database/models/telegram_entities.py`
- Create: `migrations/versions/<new_revision>_cry4f_owner_notifications.py`
- Test: `tests/unit/test_owner_notification_migration.py`
- Test: `tests/e2e/test_owner_notification_schema_e2e.py`

**Interfaces:**
- `OperationalAlertRecipientSnapshot`: duy nhất theo `(workspace_id, outbox_event_id)`, gồm thời điểm snapshot và `recipient_count`; luôn tạo row kể cả count bằng 0.
- `OperationalAlertDelivery`: duy nhất theo `(workspace_id, outbox_event_id, telegram_binding_id)`, giữ membership/binding, state, attempts, lease/available/completed timestamps, mã lỗi và cờ outcome không rõ.
- Composite FK, CHECK state/attempts, index claim-ready, FORCE RLS; worker chỉ có quyền cột cần thiết để claim/update delivery, Admin Web chỉ SELECT trong scope, `PUBLIC`/app không có quyền ghi hoặc DELETE.

- [x] Viết unit migration/model tests cho FK workspace, uniqueness của manifest rỗng/non-empty, uniqueness delivery, CHECK states/attempts, và migration chain.
- [x] Chạy test mới trước khi sửa model/migration; xác nhận RED ở manifest/delivery schema còn thiếu.
- [x] Chạy `uv run pytest tests/unit/test_owner_notification_migration.py -q`; kiểm một head bằng `uv run alembic heads`.
- [x] Viết Compose E2E tạo workspace/event/binding thật trong DB và kiểm RLS, effective grants qua role inheritance, chặn update/delete trái phép.
- [x] Tạo migration từ head thực tế; đảm bảo upgrade fresh và upgrade DB có CRY-274 history không sửa/xóa outbox, receipt hoặc alert cũ.
- [x] Thiết kế downgrade fail-closed: khi manifest/delivery có evidence thì Alembic từ chối downgrade với hướng dẫn operator; khi chưa có evidence chỉ được drop schema an toàn. Compose test cả hai trường hợp, không xóa thầm evidence.
- [x] Chạy `uv run alembic upgrade head`, `uv run alembic check`, `uv run alembic heads`, `uv run pytest tests/unit/test_owner_notification_migration.py tests/e2e/test_owner_notification_schema_e2e.py -q --tb=short`; không có skip. Regression chạy lại trên head `n7b8c9d0e1f2` ở Task7.
- [x] Ghi migration revision, ACL/RLS evidence và kết quả vào implementation memory; đọc lại trước khi kết thúc ticket.

### Task 2: Snapshot recipient và consumer delivery riêng từng Owner

**Files:**
- Modify: `src/trading_bot/application/operational_alert_outbox.py`
- Create if separation is needed: `src/trading_bot/application/owner_telegram_delivery.py`
- Modify: `src/trading_bot/adapters/telegram/bot_api_sender.py` only for normalized outcome classification; không đổi Telegram transport contract không cần thiết.
- Test: `tests/unit/test_owner_notification_delivery.py`
- Test: `tests/e2e/test_owner_notification_delivery_e2e.py`

**Interfaces:**
- `OperationalAlertOutboxConsumer.process_once(...)` giữ API gọi hiện tại nhưng claim/ack/retry từng delivery.
- `ensure_operational_alert_recipient_snapshot(session, *, workspace_id, event_id, now)` tạo manifest và recipient rows atomically, idempotent khi worker chạy đồng thời; marker rỗng không được resolve lại.
- Mỗi attempt revalidate membership `ACTIVE`, role Owner và binding verified/unrevoked; không đọc/ghi recipient ngoài workspace của worker.

- [x] Viết unit test cho snapshot hai Owner trong workspace A, Owner workspace B bị loại, snapshot 0 recipient, fan-out race/duplicate worker, late binding không được thêm, revoke/role loss hủy pending.
- [x] Viết unit test cho partial delivery: một Owner `SENT`, recipient thứ hai lỗi thì retry không gửi lại recipient `SENT`; known Telegram rejection, retryable 429/5xx và transport timeout được phân loại riêng.
- [x] Viết unit test cho crash/timeout sau khi fake Telegram đã nhận message nhưng trước DB commit: ghi `TELEGRAM_OUTCOME_UNKNOWN`, retry hữu hạn, message dùng cùng event reference; chấp nhận possible duplicate.
- [x] Chạy test mới trước khi sửa consumer; xác nhận RED ở snapshot/delivery semantics.
- [x] Implement per-delivery claim/lease/retry/dead-letter, audit đã khử nhạy cảm và message có mã event ổn định; không lưu chat ID trong event/delivery payload.
- [x] Chạy unit regression gồm `tests/unit/test_owner_notification_migration.py`, `tests/unit/test_owner_notification_delivery.py` và `tests/unit/test_cry274_operational_alert_outbox.py`: **17 passed, 0 skipped**.
- [x] Compose E2E fake sender kiểm snapshot/race, revoke-before-send, partial retry, empty snapshot không mở recipient mới, Telegram outage không rollback mutation; schema + delivery + legacy outbox E2E: **3 passed, 0 skipped**.
- [x] Chạy `uv run alembic check` và `uv run alembic heads` trên DB Compose đã upgrade; xác nhận schema model/migration khớp, sole head hiện hành `n7b8c9d0e1f2`.
- [x] Ghi rõ giới hạn at-least-once, outcome không chắc chắn và kết quả vào implementation memory; đọc lại.

### Task 3: Producer coverage cho runtime, cấu hình và strategy

**Files:**
- Modify: `src/trading_bot/application/operational_alert_outbox.py`
- Modify: producer paths hiện có trong `src/trading_bot/application/bot_operations.py`, `bot_runtime_control.py`, `flatten_all.py`, `account_activity_guard.py`, `learning_incident_entry_hold.py`.
- Modify: `src/trading_bot/admin/settings_service.py`, `risk_appetite_service.py`, `strategy_release_service.py`.
- Test: `tests/unit/test_owner_notification_producers.py`
- Test: `tests/e2e/test_owner_notification_producers_e2e.py`

- [x] Viết unit tests cho server-side event allowlist/formatter, không gửi draft/no-op/retry nội bộ, và redaction với reason/url/payload do caller cung cấp.
- [x] Chạy producer unit test trước khi nối producer; xác nhận RED cho event coverage còn thiếu.
- [x] Nối `settings.published`, `risk_appetite.published`/rollback hiệu lực, `strategy_release.published`/`retired`/universe release và runtime events hiện có; enqueue trong cùng transaction với audit/mutation.
- [x] Giữ mode/workspace/resource labels tối thiểu; không đưa raw diff, secret, tài khoản, số dư, PnL hoặc Telegram ID vào event/message.
- [x] Chạy `uv run pytest tests/unit/test_owner_notification_producers.py tests/unit/test_cry274_operational_alert_outbox.py -q`.
- [x] Viết Compose E2E mỗi producer tạo đúng một outbox event khi trạng thái đổi và 0 event khi no-op/draft; kiểm mutation/audit/outbox atomic. Chạy `uv run pytest tests/e2e/test_owner_notification_producers_e2e.py -q --tb=short` với fake sender.
- [x] Chạy `uv run alembic check`, `uv run alembic heads` và regression migration E2E schema ticket 1; không tạo thêm migration nếu schema không đổi. Regression cuối đạt trên sole head `n7b8c9d0e1f2`.
- [x] Cập nhật implementation memory và đọc lại event mapping với allowlist trong spec.

### Task 4: Approval lifecycle events qua SEC-21

**Dependencies:** CRY-471 (approval service/state machine), CRY-472 (decision API), CRY-473 (settings/risk integration), CRY-474 (bot/strategy integration), CRY-476 (runtime consume/release integration), và WP-04F Tasks 1–2.

**Files:**
- Modify: `src/trading_bot/admin/approval_service.py` (được tạo trong SEC-21) và các SEC-21 adapter cần thiết để giữ transaction boundary.
- Modify: `src/trading_bot/application/operational_alert_outbox.py` allowlist/history-only handling.
- Test: `tests/unit/test_owner_approval_notification_events.py`
- Test: `tests/e2e/test_owner_approval_notification_e2e.py`

- [x] Viết unit tests cho `approval.requested`, `approved`, `rejected`, `stale`, `consumed` được enqueue đúng một lần; `cancelled`/`expired` chỉ vào Admin history, không được đưa tới Telegram sender.
- [x] Chạy unit mới trước khi thêm hook; xác nhận RED (`4 failed, 3 passed`) cho lifecycle event còn thiếu.
- [x] Enqueue event trong cùng transaction với approval request/decision/consume; event có approval ID/scope/workspace, không có payload hash/diff/secret; dùng idempotency key theo approval ID + transition revision.
- [x] Viết Compose E2E request → checker approve/reject → consume và stale; xác nhận event producer bằng PostgreSQL, history-only không tạo manifest/delivery, worker outage không hoàn tác lifecycle.
- [x] Chạy unit `tests/unit/test_owner_approval_notification_events.py`, `tests/unit/test_sec21_approval_service.py`, `tests/unit/test_sec21_owner_approval_outbox_migration.py` và các regression outbox liên quan: 18 passed.
- [x] Chạy Compose E2E `tests/e2e/test_owner_approval_notification_e2e.py`, `tests/e2e/test_sec21_approval_lifecycle_e2e.py`, `tests/e2e/test_owner_notification_producers_e2e.py`; dùng fake Telegram, không gọi Bot API production.
- [x] Chạy `alembic check`, `alembic heads` và schema migration E2E; migration mới chỉ mở RLS event allowlist cho signal-worker.
- [x] Ghi dependency và các event source đã tích hợp trong memory; đọc lại.

### Task 5: Owner-only notification query và API

**Files:**
- Create: `src/trading_bot/application/owner_notifications.py`
- Create: `src/trading_bot/admin/owner_notifications_router.py`
- Modify: `src/trading_bot/app.py`
- Create: `migrations/versions/<new_revision>_wp04f_owner_notification_read_scope.py`
- Test: `tests/unit/test_owner_notification_api.py`
- Test: `tests/unit/test_owner_notification_read_scope_migration.py`
- Test: `tests/e2e/test_owner_notification_scope_e2e.py`

**Interfaces:**
- `list_owner_notifications(session, *, workspace_id, membership_id, cursor, limit=20, category=None, delivery_status=None)` trả items + `next_cursor` theo `(created_at, event_id)`.
- `get_owner_notification(session, *, workspace_id, membership_id, event_id)` trả event và delivery status của membership hiện tại; không trả chat ID hoặc danh tính Owner khác.
- `GET /api/v1/owner-notifications` và `GET /api/v1/owner-notifications/{event_id}` yêu cầu Owner role, giới hạn `limit` 1–100, `Cache-Control: no-store`.
- Migration cấp SELECT theo cột cho event allowlist, RLS kiểm membership ACTIVE + Owner role từ `app.workspace_id`/`app.membership_id`, thu hẹp delivery theo membership hiện tại và thu hồi SELECT manifest trực tiếp khỏi Admin Web; không cấp SELECT toàn bảng outbox.
- API legacy `/api/v1/incidents/operational-alerts` vẫn dùng quyền `trade:read` cũ qua projection PostgreSQL chỉ trả 14 event CRY-274 và trường đã chọn; web không được SELECT raw payload/status từ bảng outbox.

- [x] Viết unit tests cho role gate, query filter/cursor, default 20/max 100, status per current Owner và 404 đồng nhất cho event không thuộc workspace/không tồn tại.
- [x] Viết unit test migration cho đúng event allowlist, cột SELECT, Owner RLS helper/policy, current-membership delivery policy, revoke manifest, và downgrade phục hồi quyền ban đầu.
- [x] Chạy unit mới trước khi tạo query/router; xác nhận RED cho service/route chưa có.
- [x] Tạo migration và implement service/router với workspace luôn lấy từ `current_identity`; client không truyền workspace để đổi tenant; dùng Owner-only RLS cùng explicit workspace/membership predicates và chỉ tuần tự hóa field allowlist.
- [x] Viết PostgreSQL/Compose E2E với workspace A/B, hai Owner A, một Owner B, operator/analyst; xác nhận isolation và effective role/RLS.
- [x] Chạy unit API + migration: 10 passed; Compose scope E2E: 1 passed.
- [x] Chạy Compose `alembic check`, `alembic heads` (`n7b8c9d0e1f2` sole head) và schema/RLS E2E Task1: 1 passed sau khi cập nhật kỳ vọng Admin Web không đọc recipient manifest.
- [x] Bảo toàn dashboard legacy CRY-274 bằng `wp04f_legacy_operational_alerts(...)`: projection chỉ trả 14 event cũ, buộc workspace theo GUC, không cấp quyền SELECT raw payload/status cho Admin Web; regression PostgreSQL xác minh cả quyền đọc projection và denial cross-workspace.
- [x] Cập nhật implementation memory và đọc lại access matrix.

### Task 6: Admin history/detail, pagination và deep link

**Files:**
- Modify: `src/trading_bot/admin/owner_notifications_router.py`, `src/trading_bot/app.py`, `src/trading_bot/templates/admin/telegram_bindings.html`, `src/trading_bot/templates/admin/base.html`.
- Create: `src/trading_bot/templates/admin/notifications.html`, `src/trading_bot/templates/admin/notification_detail.html`, `src/trading_bot/static/pages/notifications.css`.
- Test: `tests/unit/test_owner_notification_pages.py`
- Test: `tests/e2e/test_owner_notifications_playwright.py`

- [x] Viết unit tests cho server-generated `ADMIN_PUBLIC_BASE_URL`, HTTPS/allowed host, `safe_next_path`, login redirect giữ đúng `/admin/notifications/{event_id}`, role-only route và `no-store`.
- [x] Chạy test page mới trước khi tạo template/route; xác nhận RED cho history/detail chưa có.
- [x] Tạo history page mặc định 20 item/trang, cursor pagination/filter category/status và detail page cho một event; không render Telegram ID, token, raw payload hoặc recipient identity khác.
- [x] Thêm đường dẫn history và mô tả mọi Owner linked trong workspace nhận allowlisted notifications tại `/admin/telegram`; không đổi link/revoke/MFA behavior hiện hành.
- [x] Dùng empty/error/loading states tiếng Việt, responsive UI kit hiện hành và link approval/bot/strategy chỉ sau khi kiểm tra cùng workspace.
- [x] Chạy `uv run pytest tests/unit/test_owner_notification_pages.py tests/unit/test_telegram_binding_api.py -q`.
- [x] Playwright: Owner logged-in mở history/detail, visitor login redirect quay đúng event, operator/analyst bị từ chối, workspace B không xem event A, list mặc định 20 và pagination/filter đúng. Chạy `uv run pytest tests/e2e/test_owner_notifications_playwright.py -q --tb=short` → 4 passed, 0 skipped.
- [x] Chạy Compose `alembic check`, `alembic heads` (`n7b8c9d0e1f2` sole head); UI/API không thêm migration riêng ngoài Task5.
- [x] Cập nhật hướng dẫn `docs/operations/admin-guide.md` về workspace-scoped delivery/history và ghi/đọc memory.

### Task 7: Cross-module acceptance, migration upgrade/fresh và traceability

**Files:**
- Modify: `docs/implementation/04-admin-telegram.md`, `docs/implementation/project-status.md`, `docs/operations/admin-guide.md` nếu Task6 chưa cập nhật đủ.
- Test: `tests/unit/test_owner_notification_regression.py`
- Test: `tests/e2e/test_owner_notification_workspace_scoped_e2e.py`
- Existing regression: `tests/unit/test_cry274_operational_alert_outbox.py`, `tests/e2e/test_cry274_operational_alert_outbox.py`, SEC-21 tests ở Task4.

- [x] Viết acceptance matrix cho event push/history-only, workspace scope, late link, revoke-before-send, partial delivery, ambiguous Telegram outcome, Owner/non-Owner access và pagination.
- [x] Chạy regression suite mới; điều tra lỗi CRY-274 do query ORM đọc toàn bảng và giữ quyền legacy bằng projection thay vì mở lại quyền raw.
- [x] Compose E2E dùng fake sender kiểm hai workspace, Owner A1/A2 và Owner B; trigger runtime/settings/strategy/approval events; assertion chỉ workspace tương ứng nhận tin và cross-workspace URL không tiết lộ existence.
- [x] Chạy migration trên fresh DB và DB đã có CRY-274 outbox/receipt/history; xác nhận `upgrade head`, `alembic check`, `alembic heads` có đúng một head, RLS/effective grants đúng, dữ liệu lịch sử giữ nguyên và downgrade không xóa snapshot/delivery evidence.
- [x] Unit command: `uv run pytest tests/unit/test_owner_notification_migration.py tests/unit/test_owner_notification_read_scope_migration.py tests/unit/test_owner_notification_delivery.py tests/unit/test_owner_notification_producers.py tests/unit/test_owner_approval_notification_events.py tests/unit/test_owner_notification_api.py tests/unit/test_owner_notification_pages.py tests/unit/test_owner_notification_regression.py tests/unit/test_sec21_owner_approval_outbox_migration.py tests/unit/test_sec21_approval_service.py tests/unit/test_sec21_approval_settings.py tests/unit/test_telegram_binding_api.py tests/unit/test_cry274_operational_alert_outbox.py tests/unit/test_sec18_route_policy.py -q --tb=short` → **175 passed in 36.19s, 0 skipped**.
- [x] Compose/Playwright E2E: `uv run pytest tests/e2e/test_owner_notification_schema_e2e.py tests/e2e/test_owner_notification_delivery_e2e.py tests/e2e/test_owner_notification_producers_e2e.py tests/e2e/test_owner_approval_notification_e2e.py tests/e2e/test_owner_notification_scope_e2e.py tests/e2e/test_owner_notifications_playwright.py tests/e2e/test_owner_notification_workspace_scoped_e2e.py tests/e2e/test_cry274_operational_alert_outbox.py tests/e2e/test_sec21_approval_lifecycle_e2e.py tests/e2e/test_sec21_settings_approval_e2e.py tests/e2e/test_sec21_strategy_approval_e2e.py tests/e2e/test_sec21_approval_schema_e2e.py tests/e2e/test_sec21_approval_inbox_playwright.py -q --tb=short` → **16 passed in 315.51s, 0 skipped**; schema E2E kiểm upgrade có CRY-274 history, Compose `alembic check`/head, RLS/grants và legacy projection.
- [x] Chạy Ruff check + format trên 33 file Python, mypy trên 6 source file, `uv run alembic heads` (`n7b8c9d0e1f2` sole head) và `git diff --check`; không có skip/flaky chưa xử lý. Ghi/read-back memory.
- [x] Hoàn tất acceptance WP-04F và các task con; giữ nguyên trạng thái các ticket CRY-110, CRY-274 và SEC-21.

## Dependency graph

```text
CRY-470 → CRY-471 → CRY-472 / CRY-473 / CRY-474 / CRY-475 / CRY-476 → CRY-477
CRY-479 Task1 → CRY-480 Task2 → CRY-481 Task3 ─────────────┐
                            └→ CRY-482 Task4 ← SEC-21 ─────┤
CRY-479 Task1 → CRY-483 Task5 → CRY-484 Task6 ─────────────┼→ CRY-485 Task7
CRY-481 Task3 ─────────────────────────────────────────────┘
```

## Tài liệu đồng bộ

- Cập nhật Plan 04 với WP-04F như workstream mới dưới CRY-4; CRY-110/WP-04D và CRY-274 giữ trạng thái hoàn tất phần nền.
- Cập nhật project-status và CRY-4/Plan 04 traceability khi ticket IDs được tạo. Giữ `docs/superpowers/specs/2026-11-26-owner-telegram-notifications-design.md` là contract nguồn.
- Ghi quyết định người dùng, ticket map/dependencies, nguồn Telegram Bot API và giới hạn duplicate at-least-once trong `docs/implementation/implementation-memory.md`.
