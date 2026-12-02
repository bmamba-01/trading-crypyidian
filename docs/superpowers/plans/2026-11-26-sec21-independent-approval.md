# SEC-21 Independent Approval Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development` (recommended) or `superpowers:executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Triển khai một approval ledger dùng chung, buộc người duyệt độc lập với người lập và gắn quyết định vào đúng action, scope, payload, revision, expiry và mutation.

**Architecture:** Mở rộng `approval_request` và quyền PostgreSQL trước; xây domain policy, canonical payload, repository và service dùng chung; sau đó thêm API/inbox cùng các adapter vào settings/risk, bot/strategy, grants và runtime. Mọi mutation bắt buộc phải tiêu thụ approval một lần trong cùng transaction hoặc ghi outbox đã được duyệt; không có endpoint thực thi JSON tổng quát.

**Tech Stack:** Python 3.14, FastAPI, SQLAlchemy async, Alembic, PostgreSQL/RLS, pytest, Docker Compose, Playwright.

**Spec:** [Thiết kế SEC-21 đã được duyệt](../specs/2026-11-26-sec21-independent-approval-design.md)

## Global Constraints

- `approval_request` là ledger chuẩn duy nhất; mỗi request chỉ có một checker độc lập (`required_approvals=1`).
- Checker không thể là maker; kiểm tra cả user và membership trong cùng workspace; PostgreSQL phải giữ invariant.
- Chỉ backend chọn action, scope, environment, version/revision, payload chuẩn hóa và hash; không tin các giá trị tương ứng do client gửi.
- `INCREASE` và `UNKNOWN` cần approval; `REDUCTION`, `NEUTRAL` chỉ đi nhanh khi server chứng minh được phân loại. Pause/kill entry giữ fast path.
- Pending hết hạn sau 24 giờ; approval đã duyệt chỉ tiêu thụ được trong 5 phút và đúng một lần; dùng SEC-20 step-up mới khi checker quyết định.
- Không có `SINGLE_ADMIN_PAPER`, self-approval của Owner, quyền ghi mới ngoài permission hiện có, hoặc generic execute endpoint.
- Không tạo/bind credential, không gọi sàn, không bật Live, không gửi lệnh thật trong phạm vi SEC-21.
- Không ghi secret/token vào payload, diff, audit, fixture hoặc log. API/UI chỉ trả scope và diff đã khử nhạy cảm.
- Mỗi ticket viết test trước code; có unit test, PostgreSQL/Compose E2E và kiểm tra migration/schema. E2E dùng workspace/user/account giả và fake transport; không kết nối sàn.
- Văn bản hướng dẫn, comment, docstring và UI viết tiếng Việt; identifier/API viết tiếng Anh; cập nhật implementation memory sau từng vòng triển khai.
- Chỉ commit sau khi unit, E2E, migration checks đạt, không skip/flaky chưa điều tra và implementation memory đã cập nhật rồi đọc lại; việc push không nằm trong các ticket này.

## Review Focus

1. **Payload hoặc resource bị đổi sau duyệt:** test revision/hash/environment/scope drift phải lưu `STALE`, trả 409 và không thực hiện mutation.
2. **Maker tự duyệt hoặc quyền bị thu hồi:** test cùng user, membership inactive, checker role revoked và requester mất quyền ngay trước consume.
3. **Tranh chấp consume/replay:** hai transaction đồng thời chỉ một bên thành công; request đã dùng, rejected, cancelled hoặc expired không thể dùng lại.
4. **Đường bypass cũ và phân loại không chắc chắn:** test publish DRAFT/direct write bị khóa; `UNKNOWN` cần checker; giảm risk, pause/kill không bị chặn bởi inbox.
5. **Boundary DB/process/workspace:** test effective grant qua role inheritance, RLS scope, legacy rows và migration upgrade/fresh install.

## Bản đồ file và giao diện

- `src/trading_bot/domain/approvals.py` — action/status/risk enums, canonical payload, SHA-256 và phân loại thay đổi không phụ thuộc I/O.
- `src/trading_bot/adapters/database/models/entities.py` và migration mới trong `migrations/versions/` — schema, FK/CHECK/trigger/index/RLS/grants.
- `src/trading_bot/adapters/database/repositories/approval_requests.py` — truy vấn có scope, row lock, chuyển state và consume.
- `src/trading_bot/admin/approval_service.py` — permission/capability, expiry, stale, audit và use case tạo/quyết định/tiêu thụ.
- `src/trading_bot/admin/approval_schemas.py`, `approval_router.py`, `app.py`, `src/trading_bot/templates/admin/approvals.html` — API inbox, trang quyết định và composition chỉ trên admin-web.
- Các adapter hiện có: `settings_service.py`, `risk_appetite_service.py`, `bot_service.py`, `strategy_release_service.py`, `members_router.py`, `bot_grant_service.py`, `bot_control_router.py`, flatten/runtime service tương ứng.
- Test mới dùng tiền tố `tests/unit/test_sec21_approval_*.py` và `tests/e2e/test_sec21_approval_*_e2e.py`; UI E2E dùng hậu tố `_playwright.py`.

## Checker capability matrix

| Action | Checker capability | Vai trò được duyệt |
| --- | --- | --- |
| Tăng risk/settings/profile/bot overlay | `approval:risk:decide` | Owner, Risk Admin |
| Strategy/universe publish hoặc retire trên DEMO/LIVE | `approval:strategy_live:decide` | Owner, Risk Admin |
| Cấp role/BotGrant làm tăng quyền | `approval:member_role:decide` | Owner |
| Resume/release workspace hoặc bot sau kill | `approval:workspace_release:decide` | Owner, Risk Admin |
| Gắn account/nâng environment lên DEMO | `approval:environment_demo:decide` | Owner, Risk Admin |
| Nâng environment lên LIVE | `approval:environment_live:decide` | Owner |
| Flatten trên LIVE | `approval:flatten_live:decide` | Owner, Risk Admin |

Writer permission hiện hành vẫn bắt buộc riêng; checker capability chỉ quyết định approval và không cấp quyền ghi/thực thi.

## Thứ tự và tickets

Các task 3–7 phụ thuộc task 2 và có thể triển khai song song sau khi interface lõi được review. Task 8 bắt đầu khi task 3–7 đã tích hợp. Mỗi ticket là trực tiếp con của CRY-140; dependency giữa ticket được gắn bằng link `blocks` trong Itsaplan.

| Task | Ticket | Tiêu đề |
| --- | --- | --- |
| 1 | CRY-470 | Mở rộng approval ledger, invariant DB và quyền process |
| 2 | CRY-471 | Xây service approval dùng chung, risk policy và state machine |
| 3 | CRY-472 | Tạo API inbox và UI duyệt theo scope |
| 4 | CRY-473 | Buộc approval cho settings và risk appetite tăng rủi ro |
| 5 | CRY-474 | Gắn approval vào bot overlay và strategy/universe release |
| 6 | CRY-475 | Buộc checker độc lập khi cấp role hoặc BotGrant tăng quyền |
| 7 | CRY-476 | Bảo vệ runtime release và flatten bằng approval một lần |
| 8 | CRY-477 | Khóa bypass và nghiệm thu ma trận approval liên module |

### Task 1: Schema, legacy data và process grants

**Itsaplan:** CRY-140 child — `[SEC-21/Task1] Mở rộng approval ledger, invariant DB và quyền process`

**Files:**
- Modify: `src/trading_bot/adapters/database/models/entities.py::ApprovalRequest`
- Create: revision Alembic tuyến tính mới trong `migrations/versions/`
- Test: `tests/unit/test_sec21_approval_migration.py`, `tests/e2e/test_sec21_approval_schema_e2e.py`

**Contracts:**
- Thêm action/environment, subject/base version và expected revision, canonical payload/hash/version, expiry/consumed/decision reason và `required_approvals=1` theo schema spec.
- Hỗ trợ `STALE`; trạng thái terminal không được quay lại trạng thái hoạt động. Action/scope/requester/version/revision/payload/hash/created-at bất biến sau insert.
- Bổ sung CHECK/trigger, FK scope, index duy nhất cho request đang mở theo action + subject + version + payload hash, không cho DELETE và giữ RLS hiện hữu.
- Legacy approval chưa terminal thiếu binding → `STALE`/`LEGACY_UNBOUND`; legacy settings `PROPOSED`/`APPROVED` chưa publish → `DRAFT`, xóa metadata maker/checker inline nhưng giữ audit; lịch sử `PUBLISHED` giữ nguyên.
- Thu hồi quyền ghi `approval_request` qua `crypidian_app` và role kế thừa; cấp admin-web quyền tối thiểu (SELECT/INSERT và column-level UPDATE các lifecycle fields); runtime chỉ SELECT nếu cần; không cấp DELETE.

- [x] Viết unit migration tests cho upgrade/downgrade policy, legacy backfill, CHECK/trigger, role grant/inheritance và một Alembic head; trước implement chạy `uv run pytest tests/unit/test_sec21_approval_migration.py -q` và xác nhận RED.
- [x] Viết Compose E2E tạo DB mới và nâng DB có dữ liệu legacy; assert legacy chưa terminal thành STALE, published history nguyên vẹn, CHECK/trigger/RLS chặn self-approval và sửa payload; assert effective grants của từng process role.
- [x] Tạo migration sau head hiện hành lấy từ `uv run alembic heads`; cập nhật ORM, migration và ACL theo spec, không làm mất ledger lịch sử hoặc mở cửa sổ publish không được bảo vệ.
- [x] Chạy `uv run pytest tests/unit/test_sec21_approval_migration.py tests/unit/test_db_role_least_privilege_migration.py -q --tb=short` → 11 passed.
- [x] Chạy `uv run pytest tests/e2e/test_sec21_approval_schema_e2e.py tests/e2e/test_db_role_least_privilege.py -q --tb=short` → 2 passed, 11 subtests passed; Compose kiểm fresh install, upgrade, downgrade/re-upgrade và không skip.
- [x] Ghi kết quả migration/unit/E2E vào memory và đọc lại; đánh dấu ticket sau khi xác nhận readback.

### Task 2: Domain policy, repository và approval lifecycle

**Itsaplan:** CRY-140 child — `[SEC-21/Task2] Xây service approval dùng chung, risk policy và state machine`

**Files:**
- Create: `src/trading_bot/domain/approvals.py`, `src/trading_bot/adapters/database/repositories/approval_requests.py`, `src/trading_bot/admin/approval_service.py`
- Modify: `src/trading_bot/adapters/database/models/entities.py` chỉ nếu mapping cần đồng bộ Task 1
- Test: `tests/unit/test_sec21_approval_domain.py`, `tests/unit/test_sec21_approval_service.py`, `tests/e2e/test_sec21_approval_lifecycle_e2e.py`

**Interfaces:**
- `class RiskClassification(StrEnum)`: `INCREASE`, `REDUCTION`, `NEUTRAL`, `UNKNOWN`.
- `class ApprovalStatus(StrEnum)`: `PENDING`, `APPROVED`, `CONSUMED`, `REJECTED`, `CANCELLED`, `EXPIRED`, `STALE`.
- `class ApprovalPolicy`: `classify_change(action, before, after, environment) -> RiskClassification`; `checker_capability(action) -> str`.
- `class ApprovalService`: `create_request(actor, target, reason) -> ApprovalView`; `decide_request(actor, approval_id, decision, reason, challenge_id) -> ApprovalView`; `consume_request(session, actor, approval_id, expected_action, expected_target, expected_revision) -> ApprovalConsumeResult`.
- `ApprovalConsumeResult` phân biệt consumed và stale. Với stale, adapter không raise 409 bên trong transaction: đánh dấu/audit `STALE`, commit transaction không có mutation rồi trả 409 sau commit. Với consumed, record và mutation/outbox commit cùng transaction.
- Canonical JSON sort-key/encoding/version và SHA-256 được định nghĩa một nơi; không nhận payload/hash do client khai.

- [ ] Viết unit tests cho action allowlist/role matrix, risk classifier, canonical hash ổn định, INCREASE/UNKNOWN, expiry 24h/5m, self-approval, active membership, permission revoke, state transitions, audit event và concurrent/replay semantics.
- [ ] Viết Compose E2E cho request → decision → consume; hai transaction consume cùng approval chỉ một thành công; stale được commit và audit trước 409; request legacy không thể authorize.
- [ ] Implement domain, repository có workspace/bot/account scope và row lock, service kiểm permission, SEC-20 challenge, expiry, stale, audit append-only và one-time consume.
- [ ] Chạy `uv run pytest tests/unit/test_sec21_approval_domain.py tests/unit/test_sec21_approval_service.py tests/unit/test_sec20_action_challenge.py -q`.
- [ ] Chạy migration check `uv run alembic heads` (một head) và `uv run alembic check` trên DB Compose đã `upgrade head`; chạy `uv run pytest tests/e2e/test_sec21_approval_lifecycle_e2e.py -q`.
- [ ] Assert E2E không có transport ra ngoài, không có secret trong payload/audit/log; cập nhật và đọc lại memory.

### Task 3: API phê duyệt và inbox Admin Web

**Itsaplan:** CRY-140 child — `[SEC-21/Task3] Tạo API inbox và UI duyệt theo scope`

**Files:**
- Create: `src/trading_bot/admin/approval_schemas.py`, `src/trading_bot/admin/approval_router.py`, `src/trading_bot/templates/admin/approvals.html`
- Modify: `src/trading_bot/app.py`, navigation/template phù hợp trong `src/trading_bot/templates/admin/`
- Test: `tests/unit/test_sec21_approval_api.py`, `tests/e2e/test_sec21_approval_inbox_playwright.py`

**Interfaces:**
- `POST /api/v1/approvals`, `GET /api/v1/approvals`, `GET /api/v1/approvals/{id}`, `POST /api/v1/approvals/{id}/decision`, `POST /api/v1/approvals/{id}/cancel`.
- JSON body chỉ nhận resource reference/expected revision/reason, decision/reason và challenge ID theo schema; server resolve actor/action/scope/payload.
- Inbox phân trang, lọc status/workspace/bot/account theo quyền; chi tiết chỉ hiển thị diff, maker, scope, expiry, hash prefix và lý do đã khử nhạy cảm.

- [ ] Viết unit API tests cho auth/CSRF, request validation, scope filtering/pagination, 401/403/404/409, SEC-20 step-up và response redaction.
- [ ] Viết Playwright test với maker và checker khác nhau: maker thấy pending, không có nút tự duyệt; checker hợp lệ xem diff, challenge rồi approve/reject; maker hủy request pending; cross-workspace không đọc được.
- [ ] Implement schema/router/template, chỉ mount ở admin-web và hiển thị trạng thái `STALE` riêng với `CANCELLED`.
- [ ] Chạy `uv run pytest tests/unit/test_sec21_approval_api.py -q`.
- [ ] Chạy `uv run alembic check` trên DB Compose head và `uv run pytest tests/e2e/test_sec21_approval_inbox_playwright.py -q`; xác nhận migration head không đổi và 0 skipped.
- [ ] Cập nhật/đọc memory; ghi rõ UI không phải authorization boundary, server kiểm lại mọi action.

### Task 4: Settings, rollback và risk appetite

**Itsaplan:** CRY-140 child — `[SEC-21/Task4] Buộc approval cho settings và risk appetite tăng rủi ro`

**Files:**
- Modify: `src/trading_bot/admin/settings_service.py`, `settings_router.py`, `settings_schemas.py`, repository workspace settings, `risk_appetite_service.py`, `risk_appetite_page_router.py`
- Test: `tests/unit/test_sec21_approval_settings.py`, `tests/e2e/test_sec21_settings_approval_e2e.py`

**Interfaces:**
- Luồng `propose/approve/publish/rollback` hiện có trở thành adapter tới `ApprovalService`; không còn `DRAFT` publish trực tiếp nếu classifier yêu cầu checker.
- Payload gắn base/current version, diff effective fields, environment, expected revision và approval ID; checker identity lấy từ ledger đã consume.

- [ ] Viết unit tests cho DRAFT bypass, risk increase/unknown, neutral metadata, reduction fast path, rollback tăng risk, stale revision, và giữ các permission writer hiện hành.
- [ ] Viết Compose E2E `DRAFT → approval request → checker decision → publish`; thử direct publish, self-approval, checker revoked, tamper sau approve và giảm cap/pause; assert mutation/audit/approval cùng transaction.
- [ ] Refactor settings/risk appetite sang service chung; bỏ inline maker/checker làm nguồn authorization, giữ history/audit và không thay đổi version đã publish.
- [ ] Chạy `uv run pytest tests/unit/test_sec21_approval_settings.py tests/unit/test_admin_settings_service.py tests/unit/test_admin_settings_api.py tests/unit/test_cry428_risk_appetite.py tests/unit/test_wp04a_wp04c_admin_security.py -q`.
- [ ] Chạy `uv run alembic check`, `uv run alembic heads`, và `uv run pytest tests/e2e/test_sec21_settings_approval_e2e.py -q` trên PostgreSQL Compose đã upgrade; xác nhận một head/0 skipped.
- [ ] Cập nhật và đọc memory; xác nhận route cũ không bypass và không có kết nối sàn.

### Task 5: Bot overlay, strategy release và universe

**Itsaplan:** CRY-140 child — `[SEC-21/Task5] Gắn approval vào bot overlay và strategy/universe release`

**Files:**
- Modify: `src/trading_bot/admin/bot_service.py`, bot config version repository, `src/trading_bot/admin/strategy_release_service.py`, strategy release router/page liên quan
- Test: `tests/unit/test_sec21_approval_strategy.py`, `tests/e2e/test_sec21_strategy_approval_e2e.py`

**Interfaces:**
- Dùng `ApprovalService.create_request/decide_request/consume_request`; overlay giữ permission ghi hiện tại; Strategy release publish vẫn Owner-only maker, checker là Owner/Risk Admin theo action matrix.
- Với DEMO/LIVE, publish/retire strategy hoặc universe luôn cần checker; PAPER dùng server classifier và `UNKNOWN` fail-closed.

- [ ] Viết unit tests cho overlay direct publish bypass, strategy/universe DEMO/LIVE luôn cần checker, PAPER increase/unknown, hash/version drift, và không mở quyền Strategy Admin.
- [ ] Viết Compose E2E qua bot overlay version và strategy release: maker khác checker, replay bị từ chối, workspace/bot sai scope bị từ chối, kill/pause không bị chặn.
- [ ] Gắn approval vào publish/retire/rollback tương ứng, lưu approver từ approval đã consume, giữ revision/history và audit.
- [ ] Chạy `uv run pytest tests/unit/test_sec21_approval_strategy.py tests/unit/test_bot_config_versions.py tests/unit/test_bot_config_repository.py tests/unit/test_bot_admin_service.py -q`.
- [ ] Chạy `uv run alembic check`, `uv run alembic heads`, `uv run pytest tests/e2e/test_sec21_strategy_approval_e2e.py tests/e2e/test_multibot_config.py -q`; Compose E2E xác nhận migration hiện hành và 0 skipped.
- [ ] Cập nhật/đọc memory; không gọi exchange API hoặc activate release ngoài fixture.

### Task 6: Role membership và BotGrant

**Itsaplan:** CRY-140 child — `[SEC-21/Task6] Buộc checker độc lập khi cấp role hoặc BotGrant tăng quyền`

**Files:**
- Modify: `src/trading_bot/admin/members_router.py`, `src/trading_bot/admin/bot_grant_service.py`, `src/trading_bot/admin/bot_grants_router.py`, policy/auth module liên quan
- Test: `tests/unit/test_sec21_approval_grants.py`, `tests/e2e/test_sec21_access_grant_approval_e2e.py`

**Interfaces:**
- Mọi grant làm tăng effective permission cần `approval:member_role:decide` (Owner-only); requester vẫn phải thỏa writer permission hiện tại.
- Thu hồi/reduction có thể áp dụng ngay; role change, revoke, deactivate membership hoặc checker grant revoke phải invalidate request theo policy trước consume.

- [ ] Viết unit tests cho quyền hiệu lực (không chỉ tên role), cấp Owner/Risk Admin/Operator permission, BotGrant elevation, same-user/different-membership, revoke immediate và checker revoke.
- [ ] Viết Compose E2E cấp role/grant: direct bypass 403, hai Owner độc lập thành công, requester/membership bị thu hồi trước consume không mutate, scope tenant/BotGrant giữ đúng.
- [ ] Tích hợp adapter ở mọi PATCH/grant path đã rà; không cho quyền `approval:*:decide` tự cấp quyền ghi hoặc thực thi.
- [ ] Chạy `uv run pytest tests/unit/test_sec21_approval_grants.py tests/unit/test_db_role_least_privilege_migration.py -q`.
- [ ] Chạy `uv run alembic check`, `uv run alembic heads`, `uv run pytest tests/e2e/test_sec21_access_grant_approval_e2e.py tests/e2e/test_db_role_least_privilege.py -q`; assert migration head và RLS/effective grants.
- [ ] Cập nhật/đọc memory; audit không ghi PII/secrets.

### Task 7: Resume/release, environment enable và Live flatten

**Itsaplan:** CRY-140 child — `[SEC-21/Task7] Bảo vệ runtime release và flatten bằng approval một lần`

**Files:**
- Modify: `src/trading_bot/admin/bot_control_router.py`, workspace/bot runtime control service, environment/account mutation surface nếu đã tồn tại, flatten preview/confirm service/router
- Test: `tests/unit/test_sec21_approval_runtime.py`, `tests/e2e/test_sec21_runtime_approval_e2e.py`

**Interfaces:**
- Resume/release sau kill → `approval:workspace_release:decide`; environment DEMO → `approval:environment_demo:decide`; environment LIVE → Owner-only `approval:environment_live:decide`; flatten LIVE → `approval:flatten_live:decide`.
- Approval ràng buộc nguyên nhân kill, runtime/resource revision hoặc flatten snapshot/idempotency key. Approval consume cùng transaction với control intent/outbox; không gọi side effect bên ngoài trước commit.

- [ ] Viết unit tests cho resume sau kill, enable environment, flatten snapshot drift, approval replay, permission/action challenge, and no checker; pause/kill và giảm risk vẫn fast path.
- [ ] Viết Compose E2E bằng fake transport cho resume/release, mode enable và flatten preview→independent approval→one-time intent; assert direct route bypass fail-closed, snapshot mismatch stale và không có request mạng tới Binance.
- [ ] Gắn các route/use case hiện có vào service chung; nếu chưa có environment binding route, chỉ chốt policy interface và test không thêm credential/venue mutation.
- [ ] Chạy `uv run pytest tests/unit/test_sec21_approval_runtime.py tests/unit/test_sec20_action_challenge.py tests/unit/test_flatten_all_domain.py tests/unit/test_flatten_all_service.py tests/unit/test_mb07b_flatten_migration.py -q`.
- [ ] Chạy `uv run alembic check`, `uv run alembic heads`, `uv run pytest tests/e2e/test_sec21_runtime_approval_e2e.py tests/e2e/test_sec20_stepup_e2e.py -q`; xác nhận schema head hiện hành, 0 skipped và chỉ fake transport.
- [ ] Cập nhật/đọc memory; không mở Live, không bind key, không gửi lệnh.

### Task 8: Cross-route regression, security acceptance và tài liệu vận hành

**Itsaplan:** CRY-140 child — `[SEC-21/Task8] Khóa bypass và nghiệm thu ma trận approval liên module`

**Files:**
- Modify: route/service/test fixture còn gap được phát hiện; `docs/implementation/paper-to-live-readiness-matrix.md`, `docs/implementation/project-status.md`, `docs/implementation/implementation-memory.md`; design/plan nếu phát hiện sai khác
- Test: `tests/unit/test_sec21_approval_route_matrix.py`, `tests/e2e/test_sec21_approval_regression_e2e.py`

**Deliverable:** Ma trận action → writer permission → checker capability/role → workspace/bot/account/environment scope → SEC-20 challenge → approval binding → audit/transaction, đối chiếu route thực tế. CRY-460 vẫn là ticket tiếp theo cho Live action coverage rộng hơn; Task 8 chỉ khép contract SEC-21 và các integration đã liệt kê ở CRY-140.

- [ ] Viết unit route matrix test liệt kê mọi endpoint cũ/new có thể mutate 8 nhóm action; test không tồn tại route bypass, Owner không tự duyệt và pause/kill giữ fast path.
- [ ] Viết Compose E2E hồi quy xuyên module: independent approval và consume một lần cho từng nhóm; cross-workspace, stale, permission revoke, legacy approval, concurrent consume, audit append-only.
- [ ] Sửa mọi bypass/gap phát hiện được; cập nhật readiness matrix và status để phân biệt SEC-21 đã có bằng chứng với CRY-460 còn mở.
- [ ] Chạy full unit regression: `uv run pytest tests/unit/test_sec21_approval_migration.py tests/unit/test_sec21_approval_domain.py tests/unit/test_sec21_approval_service.py tests/unit/test_sec21_approval_api.py tests/unit/test_sec21_approval_settings.py tests/unit/test_sec21_approval_strategy.py tests/unit/test_sec21_approval_grants.py tests/unit/test_sec21_approval_runtime.py tests/unit/test_sec21_approval_route_matrix.py tests/unit/test_sec20_action_challenge.py tests/unit/test_admin_settings_service.py tests/unit/test_admin_settings_api.py tests/unit/test_cry428_risk_appetite.py tests/unit/test_bot_config_versions.py tests/unit/test_bot_config_repository.py tests/unit/test_db_role_least_privilege_migration.py tests/unit/test_flatten_all_domain.py tests/unit/test_flatten_all_service.py -q`; không chấp nhận skip.
- [ ] Chạy `uv run pytest tests/e2e/test_sec21_approval_schema_e2e.py tests/e2e/test_sec21_approval_lifecycle_e2e.py tests/e2e/test_sec21_approval_inbox_playwright.py tests/e2e/test_sec21_settings_approval_e2e.py tests/e2e/test_sec21_strategy_approval_e2e.py tests/e2e/test_sec21_access_grant_approval_e2e.py tests/e2e/test_sec21_runtime_approval_e2e.py tests/e2e/test_sec21_approval_regression_e2e.py tests/e2e/test_sec20_stepup_e2e.py -q`; không chấp nhận skip, flaky chưa điều tra hoặc test chỉ mock cho ranh giới DB.
- [ ] Chạy `uv run alembic upgrade head`, `uv run alembic check`, `uv run alembic heads`, `uv run pytest tests/unit/test_sec21_approval_migration.py tests/e2e/test_sec21_approval_schema_e2e.py -q`; xác nhận fresh DB/upgrade legacy DB và một head.
- [ ] Chạy regression Ruff/format/mypy theo module thay đổi, `git diff --check`; cập nhật và đọc lại memory với command/output thực tế.
- [ ] Chỉ chuyển CRY-140 Done khi toàn bộ điều kiện commit trong AGENTS.md đạt; không commit nếu thiếu unit hoặc E2E evidence.

## Dependency graph

```text
Task1 DB migration → Task2 approval domain/service
                         ├→ Task3 API/inbox
                         ├→ Task4 settings/risk
                         ├→ Task5 bot/strategy
                         ├→ Task6 roles/grants
                         └→ Task7 runtime/flatten
Task3 + Task4 + Task5 + Task6 + Task7 → Task8 cross-route acceptance
```

## Kết quả tự rà soát

- Bao phủ thiết kế: ledger/state/ACL/legacy migration (1), policy/hash/expiry/STALE/consume/audit (2), API/inbox/challenge (3), toàn bộ 6 nhóm tích hợp settings, strategy, grants, runtime (4–7), route matrix/regression/readiness (8).
- Review Focus 1–5 đều được gắn test cụ thể ở Task1/2/4/6/7/8; các path UI có Playwright tại Task3.
- Mọi interface dùng `ApprovalService` chung; mutation adapters không có generic execution path. Trạng thái `STALE` terminal tách biệt `CANCELLED`.
- Mỗi task có unit, PostgreSQL/Compose E2E và migration check; Task1/8 sở hữu migration changes, các task còn lại kiểm tra DB hiện hành không drift.
- Chưa chạy test vì đây là kế hoạch/ticketization, không phải vòng implement; không có thay đổi source code.
