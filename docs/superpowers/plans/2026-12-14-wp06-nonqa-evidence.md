# WP-06 — Kế hoạch đóng gate non-QA và hành trình scorer dương tính

## Tình trạng hiện tại

Các denial/scope/race test gần nhất dùng fixture QA và xác nhận hệ thống fail-closed; chúng không cấp quyền dữ liệu thật. Ngưỡng TEST đang yêu cầu tối thiểu 1.000 mẫu tổng và 100 mẫu mỗi lớp. Chưa có entitlement non-QA và corpus đủ điều kiện; vì vậy `SHADOW`/`PAPER_GATE` tiếp tục khóa.

Kỹ thuật và phụ thuộc được tách sẵn trong Itsaplan: CRY-178/179/334 cho scope/evidence consumers; CRY-180/456 cho quyết định entitlement; CRY-181/454 cho corpus/test policy; CRY-332 cho báo cáo hiệu năng; CRY-330 cho hành trình active scorer. Không tạo issue trùng.

## Trình tự và work items

### 1. Xác nhận quyền và danh tính source

- Owner cung cấp bằng chứng license/entitlement theo đúng publisher, account, dataset, thời hạn, purpose, workspace và mode.
- Lưu digest/evidence reference và typed scope theo CRY-178; không đưa nội dung có bản quyền, token hoặc dữ liệu riêng vào issue.
- Kiểm tra bằng nguồn chính thức vào ngày áp dụng, ghi URL/ngày kiểm trong memory hoặc research document.
- Nếu không thể cấp quyền non-QA, giữ các ticket ở Blocked và không dùng synthetic fixture thay thế.

### 2. Tạo corpus TEST đủ policy

- CRY-454/181: nạp mẫu non-QA hợp pháp, chứng minh ≥1.000 mẫu và ≥100 mẫu mỗi lớp; deduplicate, kiểm phân bố thời gian, lineage đầy đủ và contamination/holdout controls.
- Mẫu `no-entry`/candidate completeness phải có reason/code và không biến thành trade hay nhãn PnL giả.
- Lưu manifest/hash immutable; thiếu mẫu, lineage, class balance hoặc source scope phải trả `INCONCLUSIVE`.

### 3. Hoàn tất exact-source consumers và race matrix

- CRY-179/334: kiểm `scorer TEST/PAPER`, aggregate performance writer, Shadow, Drift và report writer trên cùng tuple source revision/policy/purpose/time.
- Bao phủ rights revoke/shrink trước, trong và sau preflight; advisory lock ordering; transaction rollback; retry idempotency; mixed cohort hợp lệ/không hợp lệ.
- E2E phải dùng đúng principal cho seed/provision, worker, replay và reader; QA fixture chỉ được tính là negative structural evidence.

### 4. Chạy hành trình positive và rollback/restart

- CRY-332/330: sau khi có entitlement/corpus, chạy scorer active có quyền thật từ `SHADOW` đến `PAPER_GATE`, kiểm report hai cohort và decision→intent→outcome attribution.
- Chứng minh rollback, restart, active pointer/version/hash, no-entry, risk operator block và idempotency khi worker chết giữa giao dịch.
- Mọi bước thất bại giữ mode khóa; chỉ người có quyền mới phê duyệt thay đổi mode theo policy hiện hành.

## Điều kiện đóng

1. Không có lỗi/suite skip chưa điều tra trong unit và Compose PostgreSQL E2E của các tickets liên quan.
2. Report TEST đạt chính sách trên nguồn non-QA có entitlement, không chỉ trên fixture.
3. Race/scope matrix bao phủ các consumer và cả quyền hợp lệ bị thu hẹp/thu hồi.
4. Hành trình active và rollback/restart được tái hiện bằng evidence đã khử dữ liệu nhạy cảm.
5. Cập nhật memory, đọc lại, rồi mới chuyển ticket phù hợp sang Done; không tự mở `SHADOW`/`PAPER_GATE` bằng kết quả test.

## Tài liệu đầu vào

`06-ai-learning.md`, `implementation-memory.md`, `2026-11-01-wp06-learning-wbs.md`, `2026-11-12-wp06-open-gaps.md`, `2026-11-14-wp06-exact-source-use-consumers.md`, và các issue nêu trên.
