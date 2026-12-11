# Runbook Sự Cố Theo Triệu Chứng & Diễn Tập Outage (OPS07B / CRY-267)

> **Quy tắc bất biến:**
> 1. Tuyệt đối **không** dán API key, secret, password, OTP, recovery code hoặc raw token vào chat, log, ticket hay screenshot.
> 2. Mọi thao tác xoay/thu hồi/cấu hình lại secret chỉ thực hiện qua tệp bí mật nội bộ, biến môi trường ngoài repo hoặc màn hình `/admin/secrets` (Owner + MFA).
> 3. **Cầu dao (`CircuitBreaker`)** không bao giờ được tự động mở lại chỉ bằng một health ping đơn lẻ; phải qua đủ bước kiểm tra đối soát & xác nhận phục hồi.

---

## Ma trận 6 kịch bản diễn tập chuẩn (`DRILL-01` .. `DRILL-06`)

| Mã kịch bản | Nhóm sự cố | Phụ trách chính | Thời gian phát hiện mục tiêu |
| --- | --- | --- | --- |
| `DRILL-01` | Outage PostgreSQL / Control plane | Owner / Operator | <= 30 giây |
| `DRILL-02` | Outage Binance USDⓈ-M REST / WebSocket | Operator / Risk Admin | <= 60 giây |
| `DRILL-03` | Outage nhà cung cấp nguồn dữ liệu thị trường | Strategy Admin / Operator | <= 90 giây |
| `DRILL-04` | Outage Telegram Bot API | Operator / Owner | <= 120 giây |
| `DRILL-05` | Outage Model Provider / AI Analyst CLI | Strategy Admin / Reviewer | <= 120 giây |
| `DRILL-06` | Xoay vòng Secret khẩn cấp | Owner (MFA) | <= 180 giây |

---

## DRILL-01 — Outage DB / Control Plane

- **Triệu chứng:** `/health/ready` trả về `503` hoặc lỗi kết nối PostgreSQL; `outbox_pending_lag_seconds` tăng liên tục; container `admin-web` hoặc `runtime` báo `OperationalError`.
- **Kiểm tra:**
  - `docker compose ps` kiểm tra trạng thái `postgres`, `admin-web`, `signal-worker`.
  - Kiểm tra log đã qua bộ lọc che bí mật (`install_global_log_redaction`).
- **Thao tác an toàn:**
  - Không chạy reset ledger bừa bãi; nếu buộc phải khôi phục test/local phải giữ nguyên checkpoint genesis.
  - Dừng phát lệnh vào mới (`pause`), giữ nguyên vị thế đang mở và stop bảo vệ.
- **Phục hồi:**
  - Khởi động lại dịch vụ DB/worker theo thứ tự (`postgres` healthy → `migrator` kiểm tra `alembic heads` → `admin-web` / `worker`).
  - Xác nhận breaker **không** tự mở lại sau 1 ping đơn lẻ; chỉ mở lại sau khi readiness ổn định và có xác nhận của người phụ trách.
- **Bằng chứng:** Lưu `detection_seconds`, `recovery_seconds`, `correlation_id`, kết quả `/health/ready` và log sự kiện vào dossier OPS07E.

---

## DRILL-02 — Outage Binance USDⓈ-M REST / WS

- **Triệu chứng:** Cảnh báo `FEED_DEGRADED` hoặc `UNKNOWN_ORDERS_PRESENT`; lỗi `429`/`418`/`503` từ Binance; WebSocket `listenKey` mất kết nối.
- **Kiểm tra:**
  - Mở `/admin/incidents` và `/admin/live` kiểm tra số lệnh `UNKNOWN` và trạng thái cổng vào lệnh.
- **Thao tác an toàn:**
  - Đóng cổng mở vị thế mới ngay lập tức; giữ nguyên đường `PROTECTIVE_EXIT` (stop/flatten).
  - Không tự giải phóng `risk_reservation` đang `UNKNOWN` nếu chưa có bằng chứng đối soát (`evidence_id`).
- **Phục hồi:**
  - Chạy đối soát (`reconcile_unknown_order` / `reconcile_venue_reconnect`) khi REST/WS ổn định.
  - Chỉ mở lại entry khi số lệnh `UNKNOWN = 0` và độ trễ feed đạt ngưỡng bình thường.
- **Bằng chứng:** Log đối soát có `correlation_id`, danh sách `evidence_id` và thời gian phục hồi.

---

## DRILL-03 — Outage Nhà cung cấp nguồn dữ liệu (`BINANCE_USDM_REST` / Market Feed)

- **Triệu chứng:** `feed_freshness_seconds` vượt ngưỡng `90s` hoặc `feed_gap_count > 0`; `/admin/research-sources` báo nguồn cũ/gián đoạn.
- **Kiểm tra:** Xem trạng thái nguồn trên `/admin/research-sources` và chỉ số freshness trên `/admin/live`.
- **Thao tác an toàn:** Chặn sinh tín hiệu mới trên nguồn bị hở nến; không chuyển sang nến khác nguồn khi đóng vị thế (quy tắc `RT-1`).
- **Phục hồi:** Chạy backfill có kiểm chứng (`BackfillDatasetOrchestrationService`) khép gap nến, xác nhận checksum/rights trước khi mở lại.
- **Bằng chứng:** Ảnh chụp độ trễ trước/sau backfill, `correlation_id` và ghi chú follow-up.

---

## DRILL-04 — Outage Telegram Bot API

- **Triệu chứng:** `telegram_delivery_dead_count > 0` hoặc cảnh báo `TELEGRAM_DELIVERY_DEAD`; `/admin/notifications` hiển thị `DEAD`.
- **Kiểm tra:** Kiểm tra `/admin/notifications` và `/admin/incidents/operational-alerts`.
- **Thao tác an toàn:** Tuyệt đối không nới lỏng `pause`/`kill` chỉ vì Telegram không gửi được tin; mọi cảnh báo vẫn lưu bền vững trên Admin Web.
- **Phục hồi:** Khi Telegram API thông lại, xác nhận tin nhắn thử qua `/admin/telegram` (`send_telegram_test_message`) và kiểm tra `ConsumerReceipt`.
- **Bằng chứng:** Mã `outbox_event_id`, `ConsumerReceipt` và thời điểm khôi phục gửi tin.

---

## DRILL-05 — Outage Model Provider / AI Analyst CLI

- **Triệu chứng:** AI Analyst run báo lỗi timeout/provider unreachable; model scorer rơi vào `ABSTAIN` hoặc `MODEL_DRIFT_OR_OOD`.
- **Kiểm tra:** Mở `/admin/ai-analyses` và `/admin/learning/scoring` kiểm tra callout `role="alert"`.
- **Thao tác an toàn:** Giữ chế độ fail-closed (`ABSTAIN` / tắt scorer overlay), không chặn luồng `PROTECTIVE_EXIT` của bot.
- **Phục hồi:** Kiểm tra kết nối provider hoặc giữ fallback rule-based an toàn; xác nhận lại health trước khi bật scorer.
- **Bằng chứng:** `run_id`, `correlation_id`, số liệu abstain trước và sau khi khôi phục.

---

## DRILL-06 — Xoay vòng Secret Khẩn Cấp

- **Triệu chứng:** Nghi ngờ rò rỉ khóa API / secret SMTP / webhook secret hoặc đến kỳ xoay vòng định kỳ.
- **Kiểm tra:** Mở `/admin/audit` (kiểm tra chuỗi băm `?verify=1`) và `/admin/secrets`.
- **Thao tác an toàn:**
  - Owner (đã xác minh MFA gần đây) vào `/admin/secrets` xoay `reference_key` qua `SecretRotationService`.
  - Thu hồi phiên đăng nhập nghi ngờ trên `/admin/account` hoặc `/admin/members`.
  - Không dán giá trị secret mới vào log hay chat.
- **Phục hồi:** Khởi động lại worker đọc tệp secret mới, xác nhận `audit_event` ghi `secret.rotated` và kiểm tra canary redaction.
- **Bằng chứng:** `secret_reference_id`, `audit_event` hash, xác nhận `contains_secret_canary == False`.

---

## Mẫu tổng hợp vào Dossier OPS07E

```json
{
  "scenario": "DRILL-01",
  "owner_role": "owner",
  "detection_seconds": 12,
  "recovery_seconds": 45,
  "breaker_cleared_by_single_ping": false,
  "follow_up": "Theo dõi outbox lag trong 24h sau diễn tập."
}
```
