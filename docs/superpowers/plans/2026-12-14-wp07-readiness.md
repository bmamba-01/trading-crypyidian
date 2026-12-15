# WP-07 — Kế hoạch readiness, vận hành và chuyển môi trường

## Tình trạng hiện tại

Trader analytics đã có report MTM/MFE/MAE/benchmark (CRY-372) ở service, web report/CSV và test. Backup/restore, circuit breaker, security/dependency inventory và CRY-462 secret boundary có code slice, nhưng readiness production chưa được nghiệm thu theo hạ tầng thật. Live luôn bị khóa.

CRY-457 đã phân rã Task0–Task11 (CRY-458–469). CRY-462 còn chờ Owner chọn secret provider, firewall policy/external network và IP egress; CRY-459/461 cũng chờ điều kiện account/host. Không tạo issue lặp.

## Trình tự

### Giai đoạn A — Xác nhận nguồn trạng thái và thông số Owner

- CRY-458: lập ma trận hiện trạng code/evidence, Demo/LIVE policy, security findings và quyết định cần Owner/Risk/Security ký.
- CRY-459: Owner xác nhận điều kiện account/region, role/API permission, emergency contact và phương án thu hồi key; không gửi secret lên ticket/chat.
- CRY-464: cấu hình Risk Owner đã ký được xác nhận trong hoạt động Itsaplan ngày 12/12; ticket hiện Done. Giữ evidence nhạy cảm ngoài Git. Chỉ mở lại nếu profile hết hạn, account/build binding đổi hoặc Owner thay đổi thông số; code test không thay chữ ký.

### Giai đoạn B — Secret, host và preflight

- CRY-461/462: tách mode/account/host/key, external network, egress allowlist và secret provider; production chỉ mở credential qua execution-gateway.
- CRY-463: kiểm tra chỉ đọc account/order/position/protection và reconcile; stale, incomplete, UNKNOWN hoặc discrepancy phải giữ entry gate đóng.
- CRY-148: bảo đảm ký request, key scope tối thiểu và không withdraw/transfer; chỉ fake credentials trong test.

### Giai đoạn C — Bằng chứng vận hành triển khai

- CRY-465: chốt topology/volume/backup schedule, restore, đo RPO/RTO thực tế, health/alert/on-call.
- CRY-466/467: fault E2E, runbook, diễn tập incident, key rotation/revoke, outage DB/REST/WS/Telegram/source và recovery evidence.
- CRY-468: dossier G0–G5 chỉ gồm evidence có version, thời gian, chủ sở hữu, giới hạn và chữ ký; ghi rõ unresolved risk.
- CRY-469: canary là thao tác riêng sau khi mọi gate được ký, giới hạn theo account/strategy/cap/window và có kill switch đã diễn tập.

### Giai đoạn D — Binance Demo

CRY-155/296/297 mở lại khi WP-03A–D ổn định và Owner tự provision tài khoản Demo hợp lệ. Tách tài khoản/host/key khỏi production; không gửi lệnh Demo thật trong task audit hoặc test dùng fake.

## Tiêu chí hoàn tất

- Mỗi gate có đúng owner, evidence source, expiry, test/evidence link và trạng thái; thiếu đầu vào giữ Blocked.
- PostgreSQL Compose E2E, unit và fault checks liên quan đạt, không skip/flaky chưa điều tra.
- Secret/IP/account information không xuất hiện trong repository, issue, log hay artifact.
- Không có thay đổi làm LIVE enabled tự động; không coi Compose network attachment là firewall evidence.

## Đọc trước khi implement

`07-operations-release.md`, `paper-to-live-readiness-matrix.md`, `implementation-memory.md`, `2026-12-10-cry462-live-secret-boundary.md`, CRY-457 và CRY-458–469.
