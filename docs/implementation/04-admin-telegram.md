# Plan 04 — Admin web và Telegram

**Mục tiêu:** cung cấp giao diện quản trị tiếng Việt, quản lý cấu hình theo version, quyền tối thiểu và điều khiển Telegram có xác thực server-side. \
**Phụ thuộc:** [Plan 01](./01-foundation-database.md); order/trade queries ổn định từ [Plan 02](./02-trading-core-paper.md) để hoàn thiện dashboard. \
**Stories:** US-01…07, US-21, US-22, US-24, US-25, US-28. \
**Tài liệu:** [UC admin](../product/use-cases.md#4-chi-tiết-use-case), [sequence SD-01/02/12](../product/sequence-diagrams.md), [glossary](../research/glossary-vi.md), [language policy](../standards/language-policy.md).

**Admin/dashboard research:** [khảo sát dashboard bot và CSS framework 2026-11-02](../research/admin-dashboard-market-review-2026-11-02.md). Hướng đề xuất là giữ FastAPI + Jinja, self-host Bootstrap 5.3 đã pin và hỗ trợ mobile trên mọi trang Admin; nghiên cứu framework cần recheck patch/version và license trước khi thêm asset vào image.

**Nhãn môi trường:** demo tạm thời trong sản phẩm phải hiển thị là “Mô phỏng (PAPER)”. Chỉ dùng nhãn “Binance Futures Demo” khi execution thực sự kết nối venue Binance; không suy ra kết nối đó từ paper trade ledger.

## WP-04A — API, session và authorization layer

1. Xây `FastAPI` routers cho auth, workspaces, users, accounts, config, risk, watchlists, sources, strategies, trades, incidents, reports và experiments.
2. Với mỗi endpoint ghi rõ principal, workspace scope, function permission, object permission, input schema, idempotency và audit side effect.
3. Áp dụng session cookie secure/HttpOnly/SameSite, CSRF cho mutation, rate limit login/webhook và request correlation.
4. Dùng optimistic version/ETag cho config; xung đột trả thông báo tiếng Việt và không ghi đè.
5. Sinh OpenAPI mô tả bằng tiếng Việt; `operationId`, field name và error code máy đọc dùng tiếng Anh.

**Nghiệm thu:** mọi endpoint có permission test; gọi API trực tiếp cũng bị chặn theo role; mutation có audit; dữ liệu workspace khác không được lộ qua ID đoán được.

## WP-04B — Admin UI server-rendered

1. Duy trì layout FastAPI + Jinja tiếng Việt; dùng Bootstrap 5.3 tự host cho responsive grid/components và CSS thương hiệu riêng. Không đưa JavaScript framework vào vòng này; JS chỉ dùng cho chart/menu mobile cần thiết và phải self-host/pin.
2. Screens: setup, mode badge, credential ref, member/role, config draft/publish, risk limits, watchlist, strategy release, source registry, trade timeline, incident, report, experiment/promotion.
3. Mọi thuật ngữ kỹ thuật có tooltip/link glossary; hiển thị tên strategy/model tiếng Việt cùng ID/version tiếng Anh.
4. Secrets chỉ nhập mới/rotate, không render lại giá trị. Các màn hình live luôn hiển thị environment và trạng thái readiness.
5. Thêm filter, pagination, UTC/local display policy, empty/error/loading states và accessible form labels.

**Nghiệm thu:** người vận hành hiểu mode/account trước khi thao tác; UI không lộ key; thao tác không được phép không xuất hiện và API vẫn chặn khi gọi thủ công; error message có cách xử lý tiếng Việt.

## WP-04C — Configuration approval, audit và dashboards

1. Xây config lifecycle draft → validated → proposed → approved → active/retired, bất biến sau publish.
2. Bắt buộc reason cho credential/risk/strategy/live-sensitive actions; hỗ trợ dual approval khi policy yêu cầu.
3. Render audit trail có actor, thời điểm, target, before/after hash, reason và correlation ID; quyền xem audit riêng.
4. Dashboard lọc mode/strategy/symbol/time; phân tách gross/net PnL, fees, funding, slippage, drawdown, exposure, trade count và coverage. Không cộng mode hoặc quote asset khác nhau; số liệu stale/unknown/incomplete hiển thị rõ trạng thái thay vì zero.
5. Báo cáo phải nêu dữ liệu chưa đủ và khác biệt PAPER/DEMO/LIVE; export giữ phạm vi/filter/version.

**Nghiệm thu:** config version conflict không mất dữ liệu; dashboard không gộp mode; audit có thể truy từ lệnh về config và người duyệt. Tất cả trang dùng được ở viewport mobile, không tràn ngang vì nav/form/table; chart chỉ nhận series authoritative có đơn vị, currency, time range và freshness.

### LIVE-MON — theo dõi bot trực tiếp (CRY-429, 17/11/2026)

- **Màn hình:** `/admin/live?bot=<id>&bot=…` (mặc định mọi bot đang bật, tối đa 50). Dòng sự kiện (nến đóng → quyết định/lý do bỏ → reservation → lệnh → khớp → dời SL → đóng kèm PnL ròng, R, funding), vị thế mở (mark, % tới SL/TP, R hiện tại, thời gian giữ, funding), vốn/drawdown ước tính theo mark (gộp + từng bot), kill switch workspace, đánh giá ngắt mạch, độ trễ feed nến 1m/mark/outbox, lệch đồng hồ app↔DB, nhịp tim runtime.
- **Đẩy dữ liệu:** SSE `GET /admin/api/live/stream` (`fastapi.sse`, sự kiện `events` có `id` = con trỏ `created_at`, `state` mỗi 2 nhịp × 1,5 s, `rotate` sau 300 s để trình duyệt kết nối lại + xác thực lại, `auth` khi phiên hết hạn); fallback `GET /admin/api/live/snapshot?since=` poll 4 s. Tối đa 4 luồng/membership (429 + `Retry-After`).
- **Nguồn & phạm vi:** đọc ledger PAPER (`bot_decision`, `risk_reservation`, `order_intent`, `fill`, `position_event`, `trade`, `trade_cost`, `trade_plan`) + outbox `paper.order_intent.expired` trong **một** transaction READ ONLY/REPEATABLE READ ngắn mỗi nhịp; lọc `workspace_id` + `bot_id = ANY(...)` tường minh, RLS `bot_member_isolation`, grant `bot:report:read` từng bot. Không giữ kết nối giữa các nhịp, không khóa hàng, không gọi runtime/sàn.
- **Chỉ đọc:** điều khiển (tạm dừng, kill switch, đóng toàn bộ vị thế) vẫn qua form có CSRF + MFA; trang chỉ dẫn link. Telegram đã có tin mở/đóng lệnh PAPER (TG-3/TG-4) nên không thêm kênh đẩy mới.
- **Highlight/âm thanh:** sự kiện `notice` (lệnh mới, khớp) và `alert` (chạm SL/TP) được tô sáng + vào dải cảnh báo; âm thanh WebAudio do người xem tự bật (mặc định tắt vì chính sách autoplay).

## WP-04D — Telegram webhook, bind và command policy

1. Tạo one-time binding code từ web; lưu `telegram_user_id`, `chat_id`, workspace/user và thời gian bind/revoke.
2. Xác minh webhook secret header constant-time; ghi `update_id` unique để deduplicate; reject payload sai schema.
3. Allowlist command: `/bind`, `/status`, `/pause_entries`, `/resume_entries` (nếu policy cho phép), `/help`; không nhận câu lệnh tự do làm hành động trading.
4. Map command sang user đã bind, áp RBAC phía server, yêu cầu confirm cho hành động nhạy cảm và log lý do.
5. Notification đi qua outbox; retry/backoff có giới hạn; khi Telegram lỗi, alert vẫn hiện trên web.
6. Tin nhắn phải tiếng Việt, nêu mode/workspace/reason/action link, không bao giờ có secret hoặc dữ liệu riêng tư thừa.

**Nghiệm thu:** update giả/header sai bị từ chối; update lặp không lặp pause/resume; viewer không resume; Telegram outage không làm pause/resume state bị đoán sai.

## WP-04E — Hướng dẫn vận hành và kiểm tra giao diện

Viết `docs/operations/admin-guide.md` tiếng Việt: khởi tạo owner, bật MFA, bind Telegram, thêm account demo, cấu hình risk/watchlist, publish config, đọc trade timeline, xử lý incident và thu hồi quyền. Có ảnh/chú giải nếu cần; thuật ngữ dẫn tới glossary.

**Kiểm tra khi triển khai:** integration tests cho RBAC/config version/webhook dedup; browser smoke tests cho Owner, Operator, Analyst và trường hợp bị từ chối; tất cả hướng dẫn phải kiểm tra với đúng phiên bản UI.

## WP-04F — Thông báo Telegram Owner theo workspace (CRY-478…CRY-485)

- **Contract đã duyệt:** tất cả Owner đang ACTIVE có Telegram binding đã xác minh trong cùng workspace nhận các event allowlist; không lấy recipient từ client, không gửi chéo workspace. Telegram chỉ đọc, không có approve/reject hay lệnh vận hành.
- **Luồng:** producer ghi OutboxEvent cùng transaction với mutation/audit; worker tạo recipient manifest một lần (kể cả tập rỗng), delivery ledger riêng từng Owner, kiểm tra lại role/membership/binding trước khi gửi và retry at-least-once. UI/API history lấy workspace từ session; trang history mặc định 20 item; link quay về đúng notification sau login.
- **Approval / SEC-21:** push approval.requested, approved, rejected, stale, consumed; cancelled và expired được lưu cho history nhưng worker không claim, không tạo manifest/delivery. Message không chứa raw diff/hash/secret, số dư/PnL hay Telegram ID.
- **Worker nhiều workspace:** `TRADING_BOT_OWNER_NOTIFICATION_WORKSPACE_IDS` là allowlist deployment CSV riêng cho alert Owner; để trống giữ hành vi cũ một workspace theo `TRADING_BOT_SIGNAL_WORKSPACE_ID`. Mỗi ID có consumer/task riêng; health chỉ trả số consumer lỗi, không trả ID tenant. Xem quy trình reconcile/thêm/gỡ tại [runbook Trader Workbench §1.3](../operations/wp07e-workbench-operations-runbook.md#13-ph%E1%BB%A7-notification-owner-cho-nhi%E1%BB%81u-workspace).
- **Trạng thái triển khai (02/12/2026):** CRY-479…CRY-485 đã đạt acceptance kỹ thuật; Compose/PostgreSQL + Playwright **16 passed/0 skipped**, unit/regression **175 passed/0 skipped**, Ruff/format/mypy, migration head/RLS/grant và `git diff --check` đều đạt. Giữ dashboard legacy CRY-274 bằng projection PostgreSQL giới hạn 14 event/workspace thay vì trả quyền SELECT raw outbox cho Admin Web. Xem [thiết kế](../superpowers/specs/2026-11-26-owner-telegram-notifications-design.md), [implementation plan](../superpowers/plans/2026-11-26-owner-telegram-notifications.md) và [implementation memory](./implementation-memory.md).
