# Hướng dẫn Vận hành Admin Web — Crypidian

**Phạm vi:** Tài liệu hướng dẫn thao tác và kiểm tra giao diện Admin Web dành cho các vai trò `Owner`, `Operator`, `Risk Admin`, `Strategy Admin` và `Analyst Reviewer`.

---

## 1. Đăng nhập, MFA và Bảo mật Phiên

1. Truy cập `/admin/login`.
2. Nhập **Workspace slug**, **Email**, **Mật khẩu** và mã **MFA (TOTP 6 số)** từ ứng dụng xác thực.
3. Mọi trang `/admin/*` đều trả về header `Cache-Control: no-store` để trình duyệt không lưu cache dữ liệu nhạy cảm.
4. Mọi biểu mẫu thay đổi trạng thái (`POST`) đều yêu cầu **CSRF token** hợp lệ; khi hết hạn phiên, hệ thống chuyển hướng về `/admin/login`.

### Mã khôi phục trên `/admin/account`

Tạo bộ mã bằng mật khẩu hiện tại rồi sao chép hoặc tải file `.txt` ngay. Bộ mã chỉ có trong phản hồi thao tác đó; tải lại hoặc rời trang sẽ xóa phần plaintext. Chỉ bấm tạo lại khi muốn thu hồi bộ mã cũ và thay bằng bộ mới.

---

## 2. Phân quyền theo Vai trò (RBAC)

| Vai trò | Quyền chính trên Admin Web | Hành vi bị từ chối (HTTP 403) |
| --- | --- | --- |
| **Owner** | Toàn quyền: cấu hình bot, workspace kill/release, flatten, liên kết Telegram, duyệt mô hình. | — |
| **Operator** | Xem dashboard/báo cáo, tạm dừng (`pause`) hoặc tiếp tục (`resume`) từng bot. | Bị từ chối khi kích hoạt `workspace kill/release`, đổi cấu hình chiến lược hoặc liên kết Telegram. |
| **Risk Admin** | Quản trị rủi ro, `pause`/`resume` bot, kích hoạt `workspace kill/release`, quản lý sự cố học máy. | Bị từ chối khi sửa cấu hình chiến lược hoặc duyệt mô hình. |
| **Strategy Admin** | Đọc/ghi cấu hình nháp, validate/publish cấu hình bot và watchlist. | Bị từ chối khi kích hoạt `workspace kill` hoặc thao tác giao dịch khẩn cấp. |
| **Analyst Reviewer** | Xem báo cáo, rà soát giao dịch, gắn nhãn dữ liệu, duyệt nguồn nghiên cứu và split học máy. | Bị từ chối khi `pause`/`resume` bot hoặc `workspace kill`. |

> **Quy ước cho nhà phát triển (SEC-18 deny-by-default):** Mọi HTTP route mới thêm vào router hoặc `app.py` đều phải khai báo chính sách qua `src/trading_bot/auth/route_policy.py` (`permission_route`, `bot_scoped_route`, `owner_route`, `roles_route`, `authenticated_route`, hoặc `public_route` có lý do thuộc allowlist; đồng thời khai báo rõ `csrf=CsrfMode.HEADER` / `CsrfMode.FORM` cho mọi mutation). `create_app()` và kiểm thử quét `app.routes` sẽ từ chối khởi động/fail ngay nếu có route thiếu chính sách.

---

## 3. Các Màn hình Vận hành Chính

### 3.1. Bảng điều khiển (`/admin`) & Live Monitor (`/admin/live`)
- Theo dõi trạng thái kill-switch của workspace (`ACTIVE` / `KILLED`), danh sách bot, PnL, drawdown, số vị thế mở và trạng thái circuit breaker.
- Mỗi nhãn chỉ số có nút chú giải `.metric-help`: bấm, rê chuột hoặc nhấn `Tab` + `Enter` để mở tooltip (định nghĩa, cách tính, cách đọc, giới hạn); nhấn `Escape` để đóng.

### 3.2. Quản lý Bot & Cấu hình (`/admin/bots`, `/admin/bots/new`, `/admin/bots/{bot_id}`)
- Tạo bot mới ở chế độ `PAPER` (mặc định an toàn).
- Chỉnh sửa cấu hình theo quy trình 3 bước: **Tạo bản nháp (Draft)** → **Kiểm tra hợp lệ (Validate)** → **Phát hành (Publish)**, có thể **Rollback** về phiên bản trước.
- Điều khiển runtime trực tiếp trên trang chi tiết bot: `Pause`, `Resume`, `Disable`, `Enable`.

### 3.3. Ngắt khẩn cấp & Flatten Toàn bộ (`/admin/flatten`)
- **Workspace Kill (`/admin/workspace/kill`):** khóa cổng vào lệnh mới ngay lập tức trên toàn workspace.
- **Flatten khẩn cấp (`/admin/flatten`):**
  1. Bấm **Xem trước (Preview)** để kiểm tra số bot, vị thế mở và lệnh đang chờ sẽ bị đóng/hủy.
  2. Xác nhận **Confirm Flatten**; theo dõi tiến độ qua status live region trên trang chi tiết thao tác (`/admin/flatten/operations/{operation_id}`).

### 3.4. Liên kết Telegram (`/admin/telegram`) và Lịch sử thông báo Owner (`/admin/notifications`)
- Tạo liên kết một lần (có thời điểm hết hạn rõ ràng) để ghép tài khoản Telegram với tư cách thành viên trong workspace.
- Cho phép **Thu hồi (Revoke)** liên kết và cấu hình **Topic** nhận cảnh báo.
- Giao diện tuyệt đối không hiển thị Telegram user ID thô hoặc `chat_id`.
- **Lịch sử thông báo Owner (`/admin/notifications` và `/admin/notifications/{event_id}`):** chỉ **Owner** của workspace hiện tại mới được truy cập (thành viên khác nhận `403`, sự kiện workspace khác trả `404`). Hỗ trợ phân trang cursor (mặc định 20 dòng/trang), lọc theo nhóm và trạng thái gửi Telegram của riêng Owner đang đăng nhập.
- **Deep link từ Telegram:** tin nhắn Telegram gắn mã sự kiện ổn định và liên kết HTTPS dựng từ `ADMIN_PUBLIC_BASE_URL`; khi chưa đăng nhập sẽ tự động chuyển qua `/admin/login?next=...` (`safe_next_path`) rồi quay đúng trang chi tiết sự kiện sau khi xác thực.
- **Cấu hình nhiều workspace cho `signal-worker` (`TRADING_BOT_SIGNAL_NOTIFICATION_WORKSPACE_IDS`):** khi triển khai có nhiều workspace có Owner liên kết Telegram, khai báo danh sách UUID cách nhau bằng dấu phẩy trong `TRADING_BOT_SIGNAL_NOTIFICATION_WORKSPACE_IDS` (từ chối phần tử rỗng, UUID `0` hoặc trùng lặp; nếu để trống sẽ dùng `TRADING_BOT_SIGNAL_WORKSPACE_ID` đơn). Mỗi workspace được chạy một `OperationalAlertOutboxConsumer` riêng, kiểm tra sức khỏe độc lập qua `/health/ready` (`operational_alert_worker:<workspace_id>`). Khi thêm/bớt workspace, cập nhật biến môi trường và recreate `telegram-signal-worker`.

### 3.5. Báo cáo, Biểu đồ & Nghiên cứu
- **Báo cáo & Xuất CSV (`/admin/reports`, `/admin/reports/export.csv`):** lọc theo bot, thời gian, loại giao dịch; gắn nhãn mẫu âm tính cho AI learning.
- **Biểu đồ (`/admin/chart`):** biểu đồ nến OHLC theo múi giờ `Asia/Ho_Chi_Minh`, chú giải bằng chữ không chỉ dựa vào màu sắc.
- **Strategy Cards & Microscope (`/admin/strategy-cards`, `/admin/strategy-cards/{card_id}/microscope`):** kiểm tra từng nến quyết định và lý do vào/bỏ qua lệnh.
- **AI Analyses & Signal Outcomes (`/admin/ai-analyses`, `/admin/signal-outcomes`):** xem báo cáo phân tích và kết quả tín hiệu.
- **Lịch sự kiện & Scanner (`/admin/calendar`, `/admin/scanner`):** quản lý sự kiện kinh tế và quét cặp giao dịch.

---

## 4. Hướng dẫn Trợ năng & Điều hướng Bàn phím

Admin Web hỗ trợ thao tác hoàn toàn bằng bàn phím và chế độ phóng đại **200%**:
- **Bỏ qua điều hướng:** Nhấn `Tab` ngay khi tải trang để chọn liên kết *Bỏ qua điều hướng* (`#main-content`), nhấn `Enter` để nhảy thẳng vào nội dung chính.
- **Di chuyển:** `Tab` / `Shift+Tab` di chuyển qua các liên kết, nút bấm, công tắc kiểu iOS và ô nhập liệu theo đúng thứ tự đọc; viền focus (`:focus-visible`) luôn hiển thị rõ.
- **Kích hoạt & Đóng:** `Enter` hoặc `Space` để bật/tắt công tắc, mở chú giải `.metric-help`, hoặc gửi biểu mẫu; `Escape` để đóng tooltip hoặc danh sách thả xuống.
- **Giảm chuyển động:** Tôn trọng cài đặt hệ thống `prefers-reduced-motion`.
