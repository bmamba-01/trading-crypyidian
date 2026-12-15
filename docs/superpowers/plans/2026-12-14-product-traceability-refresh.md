# Kế hoạch đồng bộ product stories/use cases với triển khai

## Lý do

`docs/product/user-stories.md` vẫn là bản PO draft v1.0 ngày 21/10/2026. Project đã có các module/WBS và hành vi bổ sung đáng kể sau mốc đó. Không thể dùng riêng backlog cũ để kết luận mọi AC hiện hành đã được làm hoặc để phân biệt backlog mới với tính năng đã giao.

Đây là task tài liệu/traceability; không tự đổi policy giao dịch, quyền, tiêu chí thương mại hoặc mở LIVE. Nội dung thay đổi về product behavior cần nêu nguồn và đưa Owner review trước khi xem là yêu cầu chuẩn.

## Các bước

### Task 1 — Kiểm kê nguồn chuẩn

- Thu thập user stories/use cases/sequence diagrams, architecture, Plan 01–07, WBS/implementation plans, project-status và ticket Itsaplan.
- Đánh dấu ngày/version, chủ sở hữu và trạng thái authority của mỗi tài liệu; giữ nguyên tài liệu lịch sử để audit.
- Tách yêu cầu sản phẩm, yêu cầu bảo mật, quyết định Owner và điều kiện vận hành bên ngoài.

### Task 2 — Lập traceability matrix

Với mỗi story/AC: ghi WP/module, API/UI/worker chính, ticket WBS, implementation/test evidence, trạng thái hiện hành và blocker. Phân biệt rõ:

- implemented + test evidence;
- implemented có điều kiện/cờ tắt;
- chưa triển khai và có ticket;
- blocked bởi Owner/source/license/venue/host;
- chưa rõ product decision.

Không coi tên file, ticket Done hay test fixture đơn lẻ là đủ bằng chứng cho quyền dữ liệu hoặc production readiness.

### Task 3 — Rà soát mâu thuẫn và phần chưa có owner decision

- Tìm story trùng, acceptance đã lỗi thời, route/UI mới chưa có AC, feature code có điều kiện chưa phản ánh trong story.
- Đề xuất cập nhật hoặc đánh dấu historical; không xóa lịch sử và không viết lại số liệu rủi ro/source rights nếu chưa có chủ sở hữu xác nhận.
- Đưa câu hỏi product/risk cần Owner quyết định thành ticket riêng; không tự tạo default.

### Task 4 — Cập nhật docs và review

- Cập nhật `docs/product/user-stories.md`, `use-cases.md` và sơ đồ liên quan để gắn mã story/AC với WBS và status; thêm một traceability index dễ tìm.
- Kiểm tra đường dẫn, mã WBS và ticket không sai; cập nhật README implementation index.
- Yêu cầu Owner review thay đổi nào làm đổi product scope/AC; ghi lại quyết định trong project-status/memory phù hợp.

## Hoàn tất khi

- Mọi story P0/P1 có mapping sang WP/task và evidence hoặc blocker rõ ràng.
- Feature đã giao, feature gated và backlog chưa làm không bị gộp chung.
- Mâu thuẫn lịch sử được chú thích thay vì âm thầm sửa.
- Link/WBS/ticket dùng đúng, tiếng Việt tuân thủ repo; thuật ngữ mới được định nghĩa EN→VI và có nguồn.
- Đây là tài liệu nên không yêu cầu chạy test ứng dụng; nếu thêm/đổi behavior spec thì giao ticket implement/test riêng.

## Kết quả đối chiếu — 15/12/2026

- Đã kiểm kê baseline user stories/use cases/sequence/technical design (21/10), Plan 01–07, project status, implementation memory, WBS cập nhật 14/12 và ticket trạng thái hiện hành trong Itsaplan `CRY`.
- Tạo [ma trận truy vết](../../product/traceability-matrix.md): bao phủ **29 story, 108 AC**; từng story có WP/module, sequence, ticket và đánh giá AC theo evidence, PAPER-only, gated, thiếu triển khai hoặc quyết định Owner. Thêm chỉ mục API/UI/worker, kiểm tra route theo router thực tế và sửa URL của risk/learning cho đúng. Ma trận ghi nguồn test cụ thể; kết quả được trích từ checkpoint dự án, không chạy lại trong task tài liệu.
- Gắn chú thích baseline/historical vào `user-stories.md`, `use-cases.md` và `sequence-diagrams.md`; sửa liên kết UC sai ở US-04 từ `UC-04, UC-25` thành `UC-04` và ghi lý do trong ma trận. Không đổi AC, priority hay trading policy.
- Nối ma trận từ `docs/implementation/README.md`; cập nhật status Product backlog và tóm tắt WP-07 hiện hành. Ghi lại CRY-373 journal đã có implementation/test trong memory 24/11; project-status cũ đã được sửa để không tiếp tục liệt kê journal là gap.
- Tạo **CRY-554** cho phần thiếu của US-08 (eligibility từ instrument, runtime enforcement và watchlist lineage) sau khi tìm không thấy issue hiện hữu trùng. Tạo **CRY-555** làm quyết định Owner cho US-26/AC3; giữ runtime integration ngoài scope cho tới khi có quyết định.
- Gaps tiếp tục có ticket/blocker: CRY-544; CRY-157/159/163; CRY-178/179/180/181/330/332/334/454/456; CRY-155/296/297 và CRY-457–469. Ma trận ghi rõ CRY-373/tracker description và một số issue description còn lịch sử cũ, không coi trạng thái `Done` riêng lẻ là evidence.
- Không chạy unit/E2E vì không đổi application behavior, đúng phạm vi docs-only của ticket. Script kiểm tra **29 story/108 AC** không bỏ sót AC; kiểm tra relative Markdown links trên 22 tài liệu thay đổi có **0 link đích bị thiếu**; `git diff --check` đạt. Đã cập nhật memory và đọc lại mục CRY-548 trước khi chốt ticket.
