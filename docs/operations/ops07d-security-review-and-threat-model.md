# Báo Cáo Review Bảo Mật & Threat Model Ký Duyệt (OPS07D / CRY-271)

**Ngày đánh giá:** 11/12/2026 · **Phạm vi:** Backend FastAPI, Admin Web (`/admin/*`), Workers, Database PostgreSQL RLS, Chuỗi cung ứng (`uv.lock`, `compose.yaml`).  
**Kết quả quét phụ thuộc (`uv audit --frozen`):** `Found no known vulnerabilities and no adverse project statuses in 56 packages`.

---

## 1. Tóm tắt Kiểm Chứng Kỹ Thuật

| Hạng mục | Cơ chế / Bằng chứng đã xác minh | Trạng thái |
| --- | --- | --- |
| **Dependency & License / SBOM** | `uv audit --frozen` (56 packages, 0 CVE); `src/trading_bot/observability/supply_chain.py` + `test_sec44_45_46_supply_chain_and_containers.py` ghim digest SHA-256, `uv.lock` | Đạt |
| **Auth / Session / MFA / Rate Limit** | `AuthService` + TOTP/Recovery codes + `SharedAuthRateLimiter` + `_require_recent_mfa` cho thao tác nhạy cảm (`CRY-502`..`CRY-509`, `CRY-273`) | Đạt |
| **Route Policy & RBAC** | `SEC-18` fail-closed route policy (`test_sec18_route_policy.py`), `AdminHTMLRoute` redirect 303 khi chưa đăng nhập, `Permission.*` rõ theo từng role | Đạt |
| **CSRF / Origin / Security Headers / CSP** | `CsrfMode.FORM` / `CsrfMode.LOGIN_COOKIE` / `CsrfMode.HEADER` + `SameSite=Strict` + `CSP default-src 'self'` + `Referrer-Policy: no-referrer` + `Cache-Control: no-store` | Đạt |
| **HTML Injection / XSS** | Quét toàn bộ `src/trading_bot/templates/**/*.html` qua `scan_templates_for_unsafe_html`: chỉ cho phép `\| safe` cho QR SVG nội bộ (`qr_svg.py`), không có script inline hay CDN ngoài | Đạt |
| **SSRF & Dữ liệu nguồn / AI Analyst** | `validate_public_fetch_url` chặn HTTP thường, `localhost`/`.local`/`.internal`, IP private/loopback/link-local/IPv4-mapped IPv6 và userinfo; AI Analyst chỉ render escaped JSON/text | Đạt |
| **Telegram Webhook & Egress** | Xác minh `X-Telegram-Bot-Api-Secret-Token`; `compose.yaml` cô lập mạng `backend: internal: true`, `exchange_egress`, `source_egress`, `telegram_egress`, container `read_only`, `cap_drop: ["ALL"]`, `no-new-privileges` | Đạt |
| **Tenant Isolation & Audit Retention** | PostgreSQL `ENABLE/FORCE ROW LEVEL SECURITY`, phân quyền tối thiểu theo role (`crypidian_admin_web`, `crypidian_signal_worker`, `crypidian_trading_runtime`), `audit_event` append-only hash chain (`test_sec33_audit_hash_chain.py`), `DATA_CLASS_RETENTION_DAYS` bảo vệ ledger | Đạt |

---

## 2. Danh Sách Finding Theo Mức Độ & Risk Acceptance

| Mã | Mức độ | Mô tả | Trạng thái / Risk Acceptance | Owner | Hạn xử lý |
| --- | --- | --- | --- | --- | --- |
| `SEC-F01` | **Critical** | Rò rỉ khóa/secret hoặc bỏ qua chữ ký duyệt lệnh Live | **Đã đóng** — `SYSTEM_SECRET_INVENTORY`, `redact_value`, `LIVE` luôn khóa mặc định & SEC-21 maker-checker | Owner / Security | Đã xử lý |
| `SEC-F02` | **High** | Tấn công CSRF / Session Hijack trên Admin Web | **Đã đóng** — `SameSite=Strict`, `HttpOnly`, CSRF token, idle timeout, thu hồi phiên trên `/admin/account` & `/admin/members` | Owner | Đã xử lý |
| `SEC-F03` | **Medium** | `admin_public_base_url` chưa ép HTTPS ở môi trường local `http://127.0.0.1:8080` | **Risk Acceptance có điều kiện:** chấp nhận `http://` chỉ trên `app_env=local`; bắt buộc HTTPS + `ALLOWED_HOSTS` tường minh khi lên Staging/Production (`reverse-proxy-tls-runbook.md`) | Owner | Trước khi mở Live / Staging |
| `SEC-F04` | **Low** | Email SMTP mặc định tắt (`smtp_enabled=false`) | **Risk Acceptance:** giữ link 1 lần `no-store` làm fallback self-host; bật Gmail SMTP App Password qua `.env` khi vận hành chính thức (`CRY-509`) | Owner | Theo nhu cầu vận hành |
| `SEC-F05` | **Info** | `uv audit` ở chế độ preview của `uv` | Tiếp tục chạy định kỳ hàng tuần trong CI/release gate (`OPS07D`) | Strategy Admin / Security | Định kỳ hàng tuần |

---

## 3. Threat Model (STRIDE)

| Nhóm STRIDE | Mối đe dọa tiêu biểu | Biện pháp giảm thiểu đang áp dụng |
| --- | --- | --- |
| **Spoofing** | Giả mạo session admin, webhook Telegram giả, giả mạo email reset | Cookie HMAC/opaque + TOTP 2FA bắt buộc, `X-Telegram-Bot-Api-Secret-Token`, token reset SHA-256 dùng 1 lần + TTL 20 phút |
| **Tampering** | Sửa cấu hình rủi ro không qua duyệt 2 người, sửa lịch sử audit/ledger | SEC-21 `ApprovalService` (chặn self-approval), trigger/hash-chain `audit_event`, `FORCE RLS` theo `workspace_id` |
| **Repudiation** | Chối bỏ thao tác pause/flatten/đổi role/cấp token reset | Mọi thao tác đều ghi `AuditEvent` có `actor_membership_id`, `request_id`, `reason`, `after_hash` |
| **Information Disclosure** | Lộ secret ra log, HTML, response cache hoặc rò giữa workspace | `install_global_log_redaction()`, `Cache-Control: no-store`, `Referrer-Policy: no-referrer`, `/admin/secrets` chỉ lưu `reference_key` |
| **Denial of Service** | Brute-force login/reset, bùng nổ metric cardinality, tồn đọng outbox | `SharedAuthRateLimiter`, `RequestBodyMaxBytes` (1 MiB / 10 MiB upload), `ALLOWED_METRIC_LABELS`, `OutboxArchiverService` + `prune_delivered_outbox_events` |
| **Elevation of Privilege** | Role thấp tự nâng quyền, SSRF từ URL nguồn nghiên cứu | `Permission.*` + `SEC-18` route policy, Owner-only `/admin/members` & `/admin/secrets`, `validate_public_fetch_url` + mạng egress tách riêng |

---

## 4. Ký Duyệt (Sign-Off)

| Vai trò | Người phụ trách | Trạng thái | Ngày ký duyệt |
| --- | --- | --- | --- |
| **Workspace Owner** | Owner (`owner@crypidian.local`) | Chờ ký trước pha Live (Paper/Local đạt) | 11/12/2026 |
| **Risk Admin** | Risk Admin | Chờ ký trước pha Live (Paper/Local đạt) | 11/12/2026 |
| **Security Reviewer** | Automated OPS07D Gate (`CRY-271`) | Đạt kiểm chứng kỹ thuật tự động | 11/12/2026 |
