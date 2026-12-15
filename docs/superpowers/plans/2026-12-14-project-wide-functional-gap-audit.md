# Rà soát GAP chức năng toàn dự án — 14/12/2026

## Kết luận

Các lỗi P1/P2 của Admin Web được xử lý trong CRY-535 và CRY-537. Không phát hiện thêm lỗi chức năng P1 chưa có ticket trong phần Admin đã rà soát. Một số tài liệu triển khai đang chậm hơn code và Itsaplan: MTM/cửa sổ lỗ WP-02 và các nền tảng quyền dữ liệu WP-05 đã có phần triển khai mới hơn mô tả cũ.

GAP chức năng mới xác nhận cần đưa vào kế hoạch là sensitivity replay cho chi phí funding/spread; evaluator hiện từ chối các giá trị này thay vì định giá chúng. Ngoài ra, gate tích hợp cuối MB-09 chưa có task con. Các luồng WP-03E, WP-05B, WP-06 và WP-07F đã có ticket phân rã, nhưng vẫn chờ bằng chứng/đầu vào bên ngoài. Backlog product stories vẫn là bản nháp 21/10, nên có thêm GAP traceability tài liệu; không dùng bản này làm kết luận product scope cuối cùng cho feature phát sinh sau ngày đó.

## Phạm vi và phương pháp

- Đối chiếu `docs/implementation/project-status.md`, `implementation-memory.md`, Plan 01–07, các WBS/plan mới nhất, `docs/product/user-stories.md`, `docs/product/use-cases.md`, mã nguồn, test hiện có và trạng thái Itsaplan project `CRY`.
- Mốc code đã commit: `dev` / `origin/dev` tại `559049df`. Kết quả test được trích từ project-status/memory; lượt audit này không chạy test.
- Các thay đổi chưa commit tại `CK-8/CRY-226` (lưu bản vẽ biểu đồ) được xem là đang làm và không tính là đã giao.
- Ticket đã có thì giữ nguyên, không nhân bản; chỉ tạo ticket cho phần chưa có issue tương ứng.

## Bảng GAP theo work package

| WP | Tình trạng đã xác minh | Gap còn lại | Ticket/plan |
|---|---|---|---|
| WP-01 | Nền tảng, RLS, auth/MFA, quản trị thành viên và outbox có triển khai. CRY-497 LocalBootstrap và CRY-238 outbox consumer đã hoàn tất. | Chưa thấy GAP chức năng chưa được ticket. | Không tạo mới. |
| WP-02 | PAPER/replay MVP đã có runtime, ledger/recovery, risk windows và MTM. `PaperMarketEventLoop` đã nối vào `trading-runtime`, chỉ PAPER; cờ `TRADING_BOT_RUNTIME_MARKET_DISPATCH_ENABLED` mặc định `false`. | Stress scenario funding/spread chưa được evaluator hỗ trợ; giá trị thiếu/stale phải tiếp tục fail-closed. Không có bằng chứng cho lợi nhuận chiến lược. | Plan [WP-02 sensitivity](./2026-12-14-wp02-cost-sensitivity.md); ticket **CRY-544**. |
| WP-03 | WP-03A–D hoàn tất MVP ngày 14/12; unit và PostgreSQL E2E theo project-status đạt. | Chạy Binance Futures Demo thật chưa thực hiện; chờ tài khoản/credential Demo và gate của Owner. LIVE tiếp tục khóa. | CRY-155, CRY-296, CRY-297; liên hệ CRY-148/CRY-462. |
| WP-04 | CRY-535 P1 và CRY-537 P2 hoàn tất; các màn hình tài khoản/thành viên và UI debt có ticket đã đóng. | Webhook Telegram production còn phụ thuộc thiết lập HTTPS/Owner; không phải lỗi Admin P1/P2 mới. | CRY-84/CRY-275; không tạo trùng. |
| WP-05 | Registry/quota, item revision/tombstone, rights worker/expiry/erasure, as-of context provider và attention calculator đã có triển khai. | Chưa có nguồn S1 được Owner phê duyệt, nên connector mạng và opinion ingestion vẫn tắt/chưa bắt đầu. | Plan [WP-05 onboarding](./2026-12-14-wp05-source-onboarding.md); CRY-157, CRY-159, CRY-163. |
| WP-06 | Scorer, trainer, registry và các consumer có nhiều kiểm tra scope/negative-path. Kết quả 14/12 khôi phục test rights-race/Task9 trên fixture QA. | Chưa có entitlement/corpus non-QA; chưa đạt TEST ≥1.000 mẫu và ≥100 mỗi lớp; chưa có hành trình positive active đủ điều kiện. Giữ `SHADOW`/`PAPER_GATE` khóa. | Plan [WP-06 evidence gate](./2026-12-14-wp06-nonqa-evidence.md); CRY-178/179/180/181/330/332/334/454/456. |
| WP-07 | Báo cáo MTM/MFE/MAE/benchmark có service, route/UI/CSV và test; runbook/backup/breaker có phần code đã hoàn tất. Risk profile CRY-464 đã ký và Done theo hoạt động 12/12. | Production readiness còn cần Owner chọn provider/host/firewall/IP, Demo account, topology, số đo RPO/RTO và on-call/alert. MB-09 integrated gate thiếu task con. | Plan [WP-07 readiness](./2026-12-14-wp07-readiness.md); CRY-457 và CRY-458–469; plan [MB-09](./2026-12-14-mb09-integration-gate.md), tickets **CRY-545–547**. |

## Mâu thuẫn tài liệu/tracker cần xử lý

1. `02-trading-core-paper.md` còn ghi chưa có MTM và chưa có semantics daily/rolling. Mã hiện có `mark_to_market_equity`, reducer replay MTM và `calculate_loss_windows`; CRY-243/255/256/372 đã hoàn thành. Limit sensitivity funding/spread vẫn đúng là còn mở.
2. `03-binance-execution.md` cần hiển thị WP-03A–D Done MVP, WP-03E blocked; phần Demo không được hiểu là đã chạy thật.
3. `05-research-ingestion.md` còn mô tả thiếu repository/worker/as-of provider/reverse lineage, trong khi các ticket CRY-160/164/165 và WP06G CRY-324/325 đã hoàn thành phần tương ứng. Connector thực vẫn phụ thuộc CRY-157/159.
4. `06-ai-learning.md` ghi trạng thái hiện hành 13/11, trong khi project-status có checkpoint mới 14/12. GAP non-QA và active journey vẫn thật, nhưng tiến độ kỹ thuật cần lấy từ checkpoint mới.
5. `07-operations-release.md` chưa phản ánh CRY-462 technical slice ngày 10/12 và phân rã OPS07F hiện tại.
6. Mô tả CRY-372 trên Itsaplan vẫn ghi “bị chặn” dù issue ở Done và implementation/test tồn tại; mô tả đã được đồng bộ. CRY-464 đã có xác nhận mới nhất ngày 12/12 rằng Owner cung cấp cấu hình risk đã ký và ticket hoàn tất; ghi chú lịch sử project-status được chú thích, không chuyển ticket về Blocked.
7. `docs/product/user-stories.md` là PO draft v1.0 ngày 21/10/2026, chưa lập traceability tới các module/WBS/ticket sau đó. Đây là gap tài liệu gây khó kiểm soát scope, không phải bằng chứng rằng code đã giao sai. Kế hoạch/ticket cập nhật riêng: [product traceability](./2026-12-14-product-traceability-refresh.md), CRY-548.
8. Kiểm tra toàn bộ Markdown local links trong `docs/` tìm thấy 44 liên kết `file://` phụ thuộc đường dẫn máy Mac/Windows và một đường dẫn SDD đã bị di chuyển. Link hiện hành được đổi sang đường dẫn tương đối trong repo/plan còn tồn tại; lượt kiểm tra cuối không còn link nội bộ hỏng. Lịch sử nội dung memory không bị viết lại ngoài phần đích liên kết.

Các trạng thái lịch sử trong memory/WBS cũ không bị viết lại; audit này là mốc tổng hợp mới. Khi có bằng chứng mới, cập nhật checkpoint hiện hành thay vì suy ra Done từ test fixture.

## Thứ tự xử lý

1. Hoàn tất plan/tickets cho WP-02 sensitivity và MB-09 integrated gate.
2. Xử lý đầu vào Owner: nguồn S1 + quyền WP-05; entitlement/corpus non-QA WP-06; tài khoản Demo và hạ tầng WP-07.
3. Chạy các test theo ticket khi bắt đầu implement; không chuyển blocker dữ liệu hoặc vận hành thành “pass” bằng fixture tổng hợp.
4. Sau mỗi nhánh triển khai, cập nhật plan/status và implementation-memory; chỉ đóng ticket khi đạt điều kiện test/commit của dự án.

## Giới hạn kết luận

Đây là rà soát tài liệu và code có đối chiếu tracker, không phải chứng nhận bảo mật hoặc đánh giá hiệu quả chiến lược. Các test result là kết quả được ghi trong memory/project-status, không được chạy lại trong lượt rà soát. Các nguồn API hiện hành và quyền dữ liệu phải được xác minh lại trước khi bật connector hoặc venue thật.
