# WP-02F — Sensitivity cho funding và spread

**Itsaplan:** CRY-544 (`[WP-02F/funding-spread-sensitivity]`), Done sau khi commit và xác minh unit/Compose E2E.

## Bối cảnh đã xác minh

WP-02F hiện hỗ trợ các scenario BASE/FEE/SLIPPAGE/PARAMETER. `backtest_sensitivity.py` chưa biểu diễn sensitivity riêng cho funding và spread; evaluator từ chối trường hợp không hỗ trợ. Cơ chế ghi funding vào PAPER/replay và các profile execution đã có phần nền, nhưng chưa đủ để tuyên bố scenario sensitivity được áp dụng xuyên suốt replay, report và persistence.

Giữ phạm vi này trong replay/PAPER. Không đổi risk caps, không phát lệnh venue, không diễn giải scenario thuận lợi thành bằng chứng profitability.

## Công việc

### Task 1 — Chốt hợp đồng chi phí và nguồn dữ liệu

- Đối chiếu cost model trong `application/backtest_sensitivity.py`, `application/backtest_replay_jobs.py`, `application/backtest_dataset_funding.py`, `application/paper_execution_profile.py` và ledger PAPER.
- Phân biệt funding được lấy từ chuỗi historical có `available_at` với funding stress override; phân biệt spread quan sát từ quote với spread stress profile.
- Quy định điểm áp dụng/đơn vị/chiều LONG-SHORT cho từng khoản; chứng minh phí không bị cộng hai lần giữa fill, ledger và evaluator.
- Thiếu, stale, sai scope hoặc không có quyền dữ liệu phải tạo trạng thái không đủ dữ liệu/denial, không thay bằng zero.

### Task 2 — Mô hình hóa scenario bất biến

- Mở rộng kiểu scenario và canonical serialization để pin funding/spread assumptions cùng version/hash của profile và dataset.
- Giữ BASE là dữ liệu gốc; stress variant không sửa manifest hoặc ledger nguồn.
- Chuẩn hóa thứ tự scenario để hash/report tái lập; từ chối field ngoài allowlist và Decimal không hữu hạn.

### Task 3 — Nối evaluator và báo cáo

- Đưa khoản chi phí vào cùng đường replay accounting được dùng bởi realized/MTM equity; không tạo đường tính PnL thứ hai.
- Bảo toàn `available_at`/as-of và nguồn quyền cho funding thật; stress override phải được đánh dấu rõ là giả định.
- Báo cáo riêng baseline và từng scenario, nêu giả định/coverage/missingness, không trộn kết quả vào profit thực tế.

### Task 4 — Kiểm thử và chứng minh

- Unit: BASE parity; funding LONG/SHORT; spread ở entry và exit; funding event trùng/thiếu/stale; profile/hash mismatch; boundary precision; scenario order/hash tất định.
- Replay regression: kiểm tra fee/funding/spread chỉ ghi nhận một lần và position/exposure/MTM theo đúng chuỗi sự kiện.
- PostgreSQL Compose E2E: persist/load scenario và report; thiếu source entitlement hoặc market event phải fail-closed, không tạo kết quả dương tính giả.
- Chạy focused unit + Compose E2E liên quan, không skip; cập nhật implementation-memory và đọc lại trước commit.

## Ranh giới và phụ thuộc

- Liên quan các capability đã có ở CRY-198, CRY-246 và CRY-252; ticket mới phải chỉ mở phần sensitivity còn thiếu, không nhân đôi lifecycle funding hoặc sensitivity đang có.
- Dữ liệu lịch sử funding/spread dùng theo source rights và point-in-time gates hiện hành. Cần kiểm tra tài liệu API/quyền hiện tại trước khi quyết định adapter hoặc schema mới và lưu URL/ngày vào memory.
- Không bật `market_dispatch`, Demo hay LIVE như một phần của task này.

## Kết quả implement — 15/12/2026

- Submission/job payload pin tùy chọn `spread_stress_rate` và `funding_cost_multiplier`; Admin replay tạo BASE, scenario từng giả định và scenario kết hợp theo thứ tự canonical. `TRAINING_BASE` từ chối cost stress.
- Spread stress là profile giả định (không tự nhận là quote lịch sử) được áp ở cả entry và exit qua `PaperExecutionPolicy`; manifest `CostModel` giữ cùng tổng rate để sizing/report không tính lặp.
- Funding multiplier trong (1, 100] chỉ nhân khoản debit funding lịch sử bằng phép làm tròn ledger `1e-18` half-even; credit không đổi và bundle/hash gốc bất biến. Thiếu coverage, settlement, mark price hoặc `as_of` phù hợp tạo trial `REJECTED / INSUFFICIENT_DATA`, BASE vẫn chạy và scenario bị từ chối vẫn persist được.
- Xác nhận hướng tính theo [Binance Funding Rates FAQ](https://www.binance.com/en/support/faq/detail/360033525031) và trường `fundingRate`, `fundingTime`, `markPrice` của [Funding Rate History API](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Get-Funding-Rate-History), kiểm tra 15/12/2026.
- Kiểm chứng: focused unit **49 passed / 0 skipped**, Ruff sạch; `tests/e2e/test_backtest_outcomes_persistence.py` Compose/PAPER **1 passed / 144.72s / 0 skipped**, gồm scenario/report/outcome round-trip và persist trial fail-closed. Probe E2E đồng bộ Alembic head hiện hành `c8e9a0b1d2f3`.

## Rà soát trước khi implement

- Kiểm tra lại `docs/research/glossary-vi.md`; nếu thêm thuật ngữ giao dịch mới, bổ sung EN→VI và nguồn trước khi chốt API.
- Đọc `docs/implementation/implementation-memory.md`, `02-trading-core-paper.md`, `wp02-integration-gates-wbs.md` và CRY-198/246/252 trước khi sửa code.
