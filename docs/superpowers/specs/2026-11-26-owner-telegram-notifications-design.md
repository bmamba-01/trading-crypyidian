# Thiết kế — Thông báo Telegram theo workspace cho Owner

**Trạng thái:** Người dùng duyệt ngày 26/11/2026; CRY-479…CRY-485 đã đạt acceptance implementation ngày 02/12/2026. Unit/regression **175 passed**, Compose/PostgreSQL + Playwright **16 passed**, 0 skipped; migration sole head `n7b8c9d0e1f2`, RLS/grants được kiểm tra. Implementation notes và kiểm chứng cuối ở [memory](../../implementation/implementation-memory.md).
**Ngày:** 26/11/2026
**Liên quan:** CRY-274/CRY-110 (Telegram operational alert outbox), CRY-140/SEC-21 (approval), CRY-4 (Admin Web)

## 1. Mục tiêu

Owner nhận Telegram khi có action/thay đổi quan trọng trong workspace mình, gồm yêu cầu và quyết định approval, cấu hình/strategy được publish hoặc retire, cùng trạng thái bot/runtime như pause, resume, kill và release. Một notification chỉ gửi cho các Owner đang hoạt động đã tự liên kết Telegram trong đúng workspace phát sinh event. Owner đăng nhập Admin Web qua link trong tin để xem đúng event và trạng thái delivery.

Đây là phần mở rộng của CRY-274. CRY-274 hiện có Telegram binding chỉ Owner tạo được, outbox retry/backoff, chống enqueue trùng theo event và bảng cảnh báo trên dashboard cho pause/resume/kill/flatten/incident/breaker. Cơ chế hiện tại không bảo đảm gửi đúng một lần tới từng chat: trạng thái delivery đang ở mức event; khi gửi nhiều chat và một chat lỗi, lần retry có thể gửi lặp tới chat đã nhận. Approval lifecycle và strategy release chưa nằm trong allowlist cảnh báo.

## 2. Mục tiêu và ngoài phạm vi

### Mục tiêu

- Gửi fan-out tới tất cả membership Owner `ACTIVE` có Telegram binding đã xác minh, chưa thu hồi, thuộc cùng `workspace_id` với event.
- Mọi event giữ scope workspace; không dùng danh sách chat toàn cục, không suy ra recipient từ dữ liệu client và không cho Owner workspace A xem notification của workspace B.
- Tách trạng thái delivery theo từng Owner để retry, dedupe và hiển thị chính xác ai đang chờ/đã nhận/gặp lỗi.
- Chụp danh sách recipient một lần ở lần fan-out đầu tiên: Owner đã link sau thời điểm này không nhận ngược notification cũ; retry dùng nguyên danh sách đã chụp.
- Retry theo ngữ nghĩa at-least-once để ưu tiên không mất cảnh báo. Khi Telegram có thể đã nhận nhưng worker không lưu được phản hồi, retry có thể gửi trùng; hệ thống không tuyên bố exactly-once.
- Admin Web có lịch sử notification phân trang, mặc định 20 item, trang chi tiết có đúng event và delivery status của Owner hiện tại.
- Telegram message có link HTTPS tới trang nội bộ; nếu Owner chưa đăng nhập thì Admin Web đưa tới login rồi quay lại đúng event.
- Giữ mọi notification ở dạng chỉ đọc; Telegram không approve/reject, pause/resume, flatten hay kích hoạt command.

### Ngoài phạm vi

- Thêm kênh email, Slack, webhook tùy ý, group chat, hoặc cài đặt chọn recipient ngoài Owner membership đã link.
- Gửi mọi tín hiệu thị trường, nến, lệnh, fill hoặc trade result như notification vận hành. Các luồng tín hiệu/PAPER report hiện có không đổi.
- Tự thực hiện approval hoặc runtime action khi người nhận click link.
- Ghi Telegram chat/user ID, token, raw payload cấu hình hoặc dữ liệu nhạy cảm vào notification content/log/audit.

## 3. Các hướng đã cân nhắc

| Hướng | Cách làm | Đánh đổi |
| --- | --- | --- |
| A — Mở rộng CRY-274 (đề xuất) | Tái dùng TelegramBinding, OutboxEvent, worker/sender/rate-limit, thêm event allowlist, delivery ledger theo từng binding và Admin notification history/deep link. | Có migration và cần tách trạng thái per-recipient; giữ một nguồn vận chuyển/retry hiện hữu. |
| B — Tạo sender approval riêng | Tạo service, queue và status UI riêng cho approval; giữ CRY-274 cho runtime. | Tách notification status, retry, audit và Telegram pacing; cùng workspace có hai pipeline và dễ gửi trùng. |
| C — Xây framework đa kênh tổng quát | Tạo notification routing/subscription abstraction cho Telegram và các kênh tương lai. | Phạm vi lớn hơn; hiện chưa có yêu cầu/kênh thứ hai, tăng schema và policy không cần thiết. |

**Khuyến nghị:** Hướng A, vì CRY-274 đã có binding Owner-only, worker Telegram, retry/backoff, event dedupe và Admin dashboard; chỉ cần bổ sung approval/strategy event coverage, status delivery riêng và màn hình lịch sử theo workspace.

**Lựa chọn người nhận của người dùng:** mọi Owner đang hoạt động đã liên kết Telegram; mỗi event chỉ tới Owner của workspace phát sinh.

## 4. Phạm vi sự kiện

Cho phép gửi theo allowlist phía server, không dùng event type tự khai từ request:

| Nhóm | Event dự kiến | Nội dung Telegram |
| --- | --- | --- |
| Approval | Push: `approval.requested`, `approval.approved`, `approval.rejected`, `approval.stale`, `approval.consumed`. `approval.cancelled` và `approval.expired` chỉ lưu trong Admin history để tránh tăng nhiễu. | Action, bot/workspace scope phù hợp, trạng thái, thời điểm; link tới approval cụ thể. Không gửi raw diff/hash/secret. |
| Cấu hình/risk | `settings.published`, `risk_appetite.published`, rollback có hiệu lực | Loại thay đổi, version, actor role, trạng thái; chi tiết sau login. |
| Strategy | `strategy_release.published`, `strategy_release.retired`, thay đổi universe có hiệu lực | Tên strategy/release đã khử nhạy cảm, phiên bản và trạng thái. |
| Bot/runtime/incident | Tái dùng `bot.paused`, `bot.resumed`, `bot.killed`, `bot.kill_released`, `bot.disabled`, `bot.enabled`, `workspace.flatten.*`, breaker/incident events hiện hành | Trạng thái trước/sau, bot và lý do đã làm sạch; link đúng bot/incident/operation. |

Không phát notification cho no-op, retry nội bộ, heartbeat, mỗi trade/fill, hoặc thay đổi draft chưa có hiệu lực. Event chỉ enqueue cùng transaction khi trạng thái nghiệp vụ thực sự đổi. Chi tiết danh sách event cuối phải khớp các producer thực tế khi lập implementation plan.

## 5. Delivery và phạm vi tenant

- Outbox event có `workspace_id` authoritative. Worker chỉ mở session của workspace, sau đó resolve membership/binding cùng workspace; chỉ nhận `user_membership.status='ACTIVE'`, role Owner hiện hành, `telegram_binding.verified_at IS NOT NULL`, `revoked_at IS NULL`.
- Recipient được định danh bằng `telegram_binding_id`/`membership_id` trong bảng delivery, không nhét `telegram_user_id` hoặc chat ID vào event payload. Gửi tới private chat id đã đọc qua role worker least-privilege; không hiển thị ID trong UI.
- Ở lần fan-out đầu tiên, tạo một bản ghi snapshot duy nhất cho mỗi `(workspace_id, outbox_event_id)`, kể cả khi recipient count bằng 0; cùng transaction tạo delivery record cho mỗi recipient được chọn. Snapshot chốt một lần: membership `ACTIVE`, có Owner role hiện tại, binding đã xác minh và chưa thu hồi trong đúng workspace. Retry đọc marker/list đã lưu và tuyệt đối không bổ sung Owner link muộn hơn. Marker rỗng ngăn event cũ tự gửi cho Owner vừa liên kết sau đó.
- Mỗi delivery có trạng thái, attempt count, available time, lease, completion time, cờ/kết quả attempt không rõ và error code đã chuẩn hóa. Retry/lock chỉ ảnh hưởng delivery của recipient đó. Trước khi gửi, kiểm tra lại binding chưa revoke, membership còn `ACTIVE` và Owner role còn hiệu lực; nếu không thì hủy delivery đang chờ.
- Dùng ngữ nghĩa **at-least-once**: không gửi lại delivery đã xác nhận `SENT`; nếu timeout/crash xảy ra sau khi Telegram nhận tin nhưng trước khi lưu `SENT`, retry có thể tạo tin trùng. Ghi attempt có kết quả không rõ, retry theo backoff hữu hạn, và thêm mã tham chiếu event ổn định vào message để nhận diện tin trùng. Đây là giới hạn của ranh giới DB ↔ Telegram, không phải bảo đảm exactly-once.
- Nếu binding bị thu hồi, membership bị disable hoặc mất Owner role trước khi gửi, hủy delivery chưa gửi và audit trạng thái; không retry vào chat đã revoke. Event mới không gửi khi không có Owner binding.
- Event notification vẫn được lưu trên Admin Web kể cả không có Owner link hoặc Telegram lỗi. Các trạng thái delivery được lưu là `PENDING`, `PROCESSING`, `SENT`, `DEAD`, `CANCELLED`. Thời gian chờ retry được biểu diễn bằng `PENDING` với `available_at` ở tương lai và `last_error_code`; không tạo trạng thái DB riêng `RETRY_WAIT`. Attempt không rõ lưu error code `TELEGRAM_OUTCOME_UNKNOWN` để Admin không nhầm với xác nhận thất bại từ Telegram. Trạng thái tổng hợp event thể hiện chưa có recipient/đang gửi/một phần đã gửi/gửi xong/có delivery lỗi.
- `approval.cancelled` và `approval.expired` là event lịch sử, vẫn được lưu trong outbox để Owner xem qua history API nhưng nằm ngoài allowlist Telegram push. Worker không claim chúng; vì vậy không tạo manifest hoặc per-recipient delivery, và Task5 cần hiển thị rõ “không gửi Telegram” thay vì xem trạng thái `PENDING` của outbox là lần gửi đang chờ.
- Audit chỉ ghi event ID, workspace, recipient count/status, actor role/action và error code allowlist; không ghi chat ID, Telegram user ID, bot token, secret, link token hoặc raw Telegram response.

## 6. Telegram message và deep link

- Message ngắn bằng tiếng Việt: loại action/event, workspace label, bot/strategy label nếu áp dụng, trạng thái trước/sau, thời điểm, mã tham chiếu event ổn định, lý do đã sanitize và link “Mở trong Admin”. Mã tham chiếu giúp Owner nhận ra bản gửi lặp khi outcome của attempt không rõ. Không gửi cấu hình risk chi tiết, tài khoản, số dư, PnL, raw approval payload hoặc Telegram ID.
- Link được server tạo từ `ADMIN_PUBLIC_BASE_URL` + route nội bộ theo event ID, không lấy URL từ payload. Route đề xuất: `/admin/notifications/{event_id}`; link approval/detail có thể mở approval đã gắn với event sau khi kiểm tra workspace.
- Link dùng HTTPS và hostname/port khớp `allowed_hosts`; từ chối scheme/host/path không thuộc cấu hình. Nếu origin không hợp lệ thì vẫn gửi notification nhưng bỏ link. `safe_next_path` của Admin login chỉ cho phép đường dẫn `/admin...`; sau đăng nhập, request được trả về đúng notification.
- Trang list/detail yêu cầu role Owner và lấy `workspace_id` từ session; event ID thuộc workspace khác hoặc không tồn tại trả cùng phản hồi không tiết lộ existence. Không dùng client query để đổi tenant.
- Trang detail hiển thị event/source, thời gian, status, resource, lý do đã sanitize, và trạng thái gửi Telegram của Owner đang đăng nhập. Có thể hiện tổng số delivery theo trạng thái nhưng không đưa chat ID hay username Telegram của Owner khác.
- Dashboard hiện tại giữ widget cảnh báo ngắn, có link tới `/admin/notifications`; lịch sử riêng phân trang 20 item/trang, filter theo nhóm/status, không tải toàn bộ outbox.

## 7. Dữ liệu, migration và quyền

- Dùng `OutboxEvent` làm nguồn sự kiện nghiệp vụ; thêm bảng snapshot theo event và bảng per-recipient delivery trong `src/trading_bot/adapters/database/models/telegram_entities.py` cùng migration Alembic.
- Snapshot có khóa workspace composite/FK tới outbox event, timestamp và recipient count; delivery có khóa workspace composite/FK tới snapshot, outbox event, telegram binding và membership; unique chống tạo snapshot/delivery trùng; CHECK state/attempts; FORCE RLS theo workspace.
- `crypidian_signal_worker` chỉ có SELECT/INSERT và UPDATE cột delivery/lease cần thiết; Admin Web chỉ đọc event allowlist khi `app.workspace_id` và `app.membership_id` chỉ tới membership ACTIVE có role `owner` trong cùng workspace. Cấp SELECT theo cột cần cho notification, RLS bằng hàm kiểm tra Owner; delivery chỉ đọc của membership hiện tại, Admin Web không đọc recipient manifest trực tiếp. `crypidian_app`/PUBLIC không có quyền ghi hoặc DELETE. Kiểm quyền effective qua role inheritance.
- Không cấp quyền đọc toàn bộ `outbox_event` cho Admin Web. History Owner query luôn thêm `workspace_id` tường minh; RLS làm hàng rào thứ hai theo identity DB transaction-local. Payload chỉ được chuyển qua serializer allowlist, không trả raw JSON. Endpoint legacy CRY-274 gọi `wp04f_legacy_operational_alerts(...)` dưới một role projection không đăng nhập: hàm kiểm tra workspace đối số bằng GUC, chỉ đọc 14 event cũ và trả reason/mode/bot ID cùng delivery metadata đã chọn; `crypidian_admin_web` không có SELECT trực tiếp trên các cột delivery hoặc payload.
- Không sửa semantics `telegram_binding` hiện hữu, mã link một lần 10 phút, SEC-20 step-up/MFA khi link/revoke, topics hoặc Telegram command.
- Migration upgrade phải giữ event/outbox lịch sử hiện có. Plan chọn downgrade fail-closed khi snapshot/delivery evidence còn tồn tại; khi schema rỗng mới được hạ an toàn. Không xóa notification/delivery evidence để ép downgrade.

## 8. API và UI đề xuất

- `GET /api/v1/owner-notifications` và `GET /api/v1/owner-notifications/{event_id}` là API authoritative cho lịch sử Owner, lấy workspace từ identity và trả trạng thái delivery của Owner hiện tại. Page size mặc định 20, tối đa 100; filter/cursor chỉ trên tập event cùng workspace.
- `GET /api/v1/incidents/operational-alerts` tiếp tục là API legacy của dashboard sự cố CRY-274 với quyền `trade:read` hiện có. Nó dùng một projection PostgreSQL giới hạn 14 event vận hành cũ, ràng buộc `workspace_id` với GUC transaction-local và trả các cột cần cho dashboard; không cấp quyền SELECT raw outbox/delivery, không đưa event approval mới vào endpoint legacy và không thay thế Owner-only access matrix của history.
- Trang Jinja `GET /admin/notifications` hiển thị lịch sử notification và `GET /admin/notifications/{event_id}` hiển thị chi tiết; cả hai Owner-only, `no-store`, tenant scoped.
- Trang `/admin/telegram` giải thích rằng mọi Owner đã link trong workspace nhận event allowlist; danh sách binding không lộ Telegram ID. Có link để xem lịch sử notification.
- Link được dựng server-side; API JSON vẫn trả 401 khi hết session, chỉ document navigation HTML mới redirect login theo route hiện hành.

## 9. Kiểm thử nghiệm thu

### Unit

- Allowlist event và formatter tiếng Việt; sanitize secret/token/url injection; URL chỉ từ configured admin base.
- Mỗi binding trong snapshot nhận đúng một delivery; retry không thêm recipient mới; retry delivery đã xác nhận `SENT` không gửi lại; dedupe khi worker chạy lại/đồng thời.
- Timeout/crash với kết quả gửi không rõ được ghi `TELEGRAM_OUTCOME_UNKNOWN` và retry at-least-once; test xác nhận duplicate có thể xảy ra trong ca mơ hồ, không khẳng định exactly-once.
- Workspace A không lấy recipient/delivery của B; chỉ Owner active verified binding; revoke/membership inactive/role revoked chặn delivery pending.
- Các trạng thái event/delivery tổng hợp đúng khi không có recipient, mọi người nhận, partial delivery, Telegram retry/dead-letter.
- Admin pagination mặc định 20, cap page size, filter/cursor, role gate và che dữ liệu Telegram của Owner khác.

### PostgreSQL/Compose E2E và Playwright

- Migration fresh/upgrade, RLS isolation, effective grants và chặn update/delete trái phép trên delivery ledger.
- Workspace A có hai Owner đã link, workspace B có Owner đã link: chỉ hai Owner A nhận event A; event B chỉ tới Owner B. Owner chưa link tại lần fan-out đầu tiên không bị nhận; binding revoke/role changed trước send bị hủy; Owner liên kết sau khi snapshot không bị thêm vào retry.
- Approval requested/approved/rejected/stale/consumed, settings/risk publish, strategy publish/retire, bot pause/resume/kill/release tạo event một lần cùng mutation/audit/outbox; no-op không tạo event. Cancelled/expired approval vẫn hiện trong Admin history nhưng không push Telegram. Telegram outage không rollback mutation; retry một recipient không ảnh hưởng delivery recipient khác.
- Playwright kiểm Owner đăng nhập mở deep link, login redirect quay về event chính xác, event ID workspace khác không lộ; list mặc định 20 và pagination/filter; detail hiển thị status Telegram của Owner đăng nhập.
- Fake sender/transport; không gửi lệnh Telegram production, không chạy bot command và không kết nối sàn.

### Vận hành

- Unit + PostgreSQL/Compose E2E + Playwright đều phải pass không skip; migration `upgrade head`, `alembic check`, một head, grant/RLS audit và memory readback đạt trước commit.
- Telegram delivery là thông tin vận hành, không phải nguồn authorization: approval/runtime mutation vẫn fail-closed nếu Telegram unavailable; không đợi notification để commit action.

## 10. Quan hệ công việc

- Phần này thành workstream mới WP-04F dưới Plan 04/CRY-4, do WP-04D/CRY-110 và CRY-274 đã hoàn tất phần nền. Epic CRY-478 liên kết tới CRY-274 (outbox/consumer), CRY-110 (Telegram binding), CRY-140/SEC-21 (approval event sources), cùng strategy/runtime producer tickets.
- Không gộp notification delivery vào điều kiện hoàn tất security invariant CRY-140: CRY-140 phải giữ được enforce approval ngay cả khi Telegram/worker lỗi. Event hooks có thể tích hợp khi các ticket SEC-21 publish/decision được triển khai.
- [Implementation plan](../plans/2026-11-26-owner-telegram-notifications.md) đã được lập; CRY-479…CRY-485 tách per-recipient schema/worker, producer coverage, Admin history/deep-link page và acceptance. Mỗi ticket chỉ rõ code, unit, PostgreSQL/Compose E2E, migration check và Playwright cho UI khi phù hợp.

## 11. Các quyết định đã chốt

**Người dùng đã chốt:** fan-out tới mọi Owner đang hoạt động đã liên kết Telegram; mỗi event chỉ tới Owner trong workspace nơi event phát sinh (*workspace-scoped*).

**Đã duyệt:** mở rộng CRY-274/outbox hiện hữu; chụp recipient tại lần fan-out đầu tiên, lưu marker kể cả khi danh sách rỗng và giữ snapshot bất biến qua retry; delivery at-least-once với khả năng tin trùng hiếm gặp khi outcome Telegram không rõ; thêm ledger delivery riêng mỗi Owner; xây trang lịch sử/detail Owner-only mặc định 20 item; notification chỉ đọc, deep link cần login và tenant scope; không gửi mọi tín hiệu/trade và không cho approve qua Telegram.

## 12. Rà soát builder và hợp đồng Telegram

- Builder check phát hiện hai điểm cần ghi rõ: thời điểm chốt recipient và kết quả mơ hồ sau khi Telegram có thể đã nhận tin. Người dùng đã duyệt snapshot ở lần fan-out đầu tiên và retry không mở rộng tập người nhận. Bổ sung snapshot marker ngay cả khi tập recipient rỗng để Owner link sau đó không nhận event cũ.
- Thiết kế chọn at-least-once để ưu tiên không bỏ mất cảnh báo quan trọng. Tài liệu chính thức Telegram Bot API `sendMessage` mô tả tham số gửi và kết quả `Message`, không có khóa idempotency của request; kiểm tra ngày 26/11/2026: [Telegram Bot API — sendMessage](https://core.telegram.org/bots/api#sendmessage). Vì vậy timeout/crash sau khi Telegram nhận tin nhưng trước khi lưu `SENT` không thể được khẳng định exactly-once qua Bot API hiện dùng. Implementation phải lưu rõ kết quả không xác định, retry hữu hạn và hiển thị mã tham chiếu event ổn định.
- Để giảm nhiễu, push chỉ cho approval được yêu cầu, quyết định approve/reject, stale và action đã consume; cancel/expire vẫn xem được sau đăng nhập trong lịch sử Admin.
