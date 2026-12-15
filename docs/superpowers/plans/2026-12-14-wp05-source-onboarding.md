# WP-05 — Kế hoạch mở connector nguồn S1 có quyền

## Tình trạng hiện tại

Registry/quota, policy administration, lưu revision metadata-only, tombstone/takedown, expiry worker, rights-change outbox, erasure workflow và as-of context provider đã có phần triển khai được nghiệm thu. Chưa có nguồn S1 cụ thể được Owner duyệt kèm endpoint, purpose và bằng chứng quyền; vì vậy không bật fetch mạng. Attention calculator chỉ là năng lực offline, không tự cấp quyền source hoặc đưa feature vào PAPER.

Tracker đã chia phần việc còn lại thành CRY-157 (quyết định nguồn), CRY-159 (connector), CRY-163 (opinion/reviewer). Không tạo issue trùng.

## Trình tự

### WP-05.0 — Owner chọn nguồn hoặc fixture-only (CRY-157)

1. Ghi publisher/provider, endpoint cụ thể, giao thức/xác thực, quota, chi phí và người sở hữu.
2. Kiểm tra điều khoản/API chính thức tại thời điểm triển khai; lưu URL/ngày kiểm và bằng chứng quyền riêng cho metadata, display/reference, embedding, training, redistribution.
3. Chốt retention, attribution, takedown/contact, giới hạn response và người phê duyệt có thẩm quyền.
4. Nếu chưa đủ bằng chứng, chốt fixture-only và giữ policy `rights_pending`, connector disabled. Fixture không được coi là license.

### WP-05B — Connector qua transport giả (CRY-159)

1. Test-first cho `ResearchSourcePort`/coordinator: reserve quota → fetch → parse/validate → append revision → commit cursor.
2. Thử timeout, 429/Retry-After, auth hết hạn, response malformed, retry/restart, duplicate, cursor conflict và cạn ngân sách.
3. Chặn redirect ra khỏi allowlist, loopback/private/link-local/metadata address, DNS rebinding, body quá lớn/sai content type; redact token và body khỏi log.
4. Đọc quyền hiện hành theo DB clock ngay tại ranh giới fetch/commit; revoke/expiry phải ngăn cursor tiếp tục bằng policy cache cũ.
5. Duy trì metadata-only; không có network thật trong Compose E2E. Chỉ thêm adapter thật sau khi WP-05.0 hoàn tất và reviewer xác nhận quyền endpoint.

### WP-05F — Opinion và reviewer (CRY-163)

Chỉ mở sau khi có quyền nguồn/kênh và identity review. Dữ liệu dự báo phải prospective, giữ công bố/thu thập/as-of, correction append-only, phân biệt `verified_channel` và `verified_performance`; không suy luận hiệu suất từ danh sách ứng viên hoặc hindsight.

## Tiêu chí hoàn tất

- Test unit và PostgreSQL Compose E2E chứng minh scope, quota, cursor, retry, redirect/SSRF denial, expiry/revoke race, tombstone/as-of và không log nội dung/secret.
- Connector mặc định tắt; status readiness phân biệt `rights_pending`, stale, thiếu coverage và lỗi fetch.
- Network adapter thật chỉ được bật khi source evidence và người duyệt đã được ghi nhận; sau đó cập nhật README/runbook và glossary nếu phát sinh thuật ngữ mới.
- Không đưa nguồn vào DecisionSnapshot/PAPER hay WP-06 nếu purpose gate không cho phép.

## Tài liệu cần đọc trước khi implement

`docs/implementation/implementation-memory.md`, `05-research-ingestion.md`, `05-research-rights-operations-runbook.md`, `2026-11-01-wp05-research-wbs.md`, `2026-11-04-wp05-deep-gap-analysis.md`, cùng issue CRY-157/159/163.
