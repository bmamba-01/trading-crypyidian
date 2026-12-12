# CRY-238 — Kiểm kê consumer, archiver và telemetry outbox

## Mục tiêu

Đóng mọi khoảng trống event outbox đã được tạo nhưng chưa có consumer rõ ràng. Consumer chỉ xử lý event thuộc workspace mà worker được cấu hình; event mới chưa phân loại vẫn nằm chờ, hiện trong telemetry và có thể kích hoạt breaker. Không xóa dữ liệu outbox trong ticket này.

## Quyết định thiết kế

| Nhóm event | Chủ sở hữu / consumer | Xử lý |
| --- | --- | --- |
| `signal.evidence.recorded.v1` | `bot-evidence-fanout` | Fan-out quyết định bot và ghi receipt như hiện tại. |
| `research.rights_changed.v1` | `wp06.dataset-rights-eligibility.v1` | Ghi invalidation và receipt như hiện tại. |
| Các event trong `OPERATIONAL_ALERT_EVENT_TYPES` | `telegram_operational_alert_worker` | Gửi Telegram theo workspace; các event history-only tiếp tục chỉ lưu trong lịch sử Admin Web. Nếu event đồng thời thuộc danh sách archive-only thì archive-only được ưu tiên để tránh thêm side effect. |
| Event PAPER, tạo bot/phiên bản cấu hình, đổi vai trò thành viên, các loại `SecurityAlertType` và event archive-only còn lại | `outbox_archive_only.v1` | Claim event theo allowlist chính xác, ghi receipt và đánh dấu đã xử lý; không phát side effect. Ledger/audit hiện có là nguồn nghiệp vụ. |
| Event ngoài catalog | Chưa phân loại | Không tự archive, không claim theo wildcard; giữ pending và tính vào metric unconsumed/lag. |

Danh sách archive-only được khai báo tường minh trong catalog. Bao gồm event PAPER (`paper.account.seeded`, các trạng thái `paper.order_intent.*`, fill, position, trade và trade cost), event tạo bot/cấu hình, `member.role_updated`, các giá trị `SecurityAlertType`, `ops.circuit_breaker.*`, `learning.incident.entry_hold.*` và `account.foreign_activity.detected`. Event archive-only giữ owner này nếu trùng với `OPERATIONAL_ALERT_EVENT_TYPES`, để không tạo đường gửi cảnh báo thứ hai.

Archiver chạy trong `trading-runtime` bằng DB role `crypidian_trading_runtime` và `runtime_workspace_id`, không mở rộng quyền của `signal-worker` hay quyền đọc payload trên `admin-web`. Lưu giữ outbox vô thời hạn ở trạng thái hiện tại; không thêm tác vụ purge. Mọi chính sách xóa sau này phải là thay đổi riêng, kiểm tra receipt và mọi tham chiếu trước khi xóa.

Telemetry báo tổng pending, thời điểm pending cũ nhất, pending chưa phân loại, pending đã retry, đang xử lý và dead-letter. Lag tính trên mọi pending trong workspace, kể cả event chưa phân loại, để breaker không bỏ qua loại event mới. Admin Web và report-reader gọi hàm `SECURITY DEFINER` chỉ trả số tổng hợp, kiểm tra active membership/workspace bằng helper hiện có; trading-runtime đọc mốc pending cũ nhất trực tiếp dưới role runtime và RLS hiện hữu để không cấp quyền gọi report helper cho runtime. Dùng role mới `crypidian_outbox_telemetry_owner` chỉ có năm cột cần thiết và policy workspace riêng. Không tái sử dụng `crypidian_admin_report_scope_owner`: migration WP-04F hiện cấp role đó quyền đọc payload để hàm lịch sử thông báo lọc trường an toàn. Không mở rộng row policy cho admin/report-reader và không cấp quyền đọc payload/ID cho role telemetry.

## Các bước thực hiện

1. Tạo catalog tập trung cho event type, owner, disposition và retention; kiểm tra không trùng lặp giữa nhóm consumer và archive-only.
2. Viết unit test trước: phân loại event; archiver chỉ claim allowlist; receipt idempotent; event chưa biết không bị claim; lỗi được ghi nhận bằng retry/dead-letter hiện hữu.
3. Thêm archiver và vòng poll có dừng graceful; gắn vào process `trading-runtime` theo đúng workspace đã cấu hình, kiểm tra startup/shutdown qua lifespan test.
4. Mở rộng outbox health/telemetry dùng catalog; chỉ trả aggregate, không để lộ payload hay event identifiers. Cấp quyền cột tối thiểu cho report-reader và kiểm tra migration downgrade/upgrade.
5. E2E PostgreSQL Compose: seed bằng role quản trị, tiêu thụ bằng `crypidian_trading_runtime`, xác minh receipt, trạng thái delivered, tenant scope, unknown event giữ pending; chạy retry/dead-letter của consumer Telegram hiện hữu bằng `crypidian_signal_worker`.
6. Cập nhật tài liệu WP-01E, bảng event ownership, project status và implementation memory; đọc lại memory mới ghi.

## Kiểm chứng trước commit

- Unit: catalog, archiver, live-monitor và telemetry liên quan.
- E2E: archiver/receipt bằng DB role thật, Telegram retry/dead-letter, migration ACL/rollback/re-upgrade.
- `uv run alembic heads`, migration check, Ruff format/check, mypy và `git diff --check`.
- Không chạy dịch vụ giao dịch LIVE, không gọi API sàn, không gửi Telegram thật.

## Giới hạn

Event security hiện được lưu archive-only; ticket không thay đổi người nhận hay nội dung thông báo bảo mật. Unknown event không bị xóa hoặc tự tiêu thụ. Không đặt TTL vì lịch sử thông báo và consumer khác có thể còn tham chiếu outbox.
