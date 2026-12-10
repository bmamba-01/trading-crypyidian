# CRY-162 — Attention/trending score mô tả

**Ngày:** 10/12/2026

**Phạm vi:** calculator thuần trên snapshot do caller đã lọc quyền; chưa tích hợp collector, DecisionSnapshot, PAPER, UI hoặc order path.

## Công thức `attention-v1`

- Ba metric: quote volume, độ lớn thay đổi OI 24h và độ lớn funding rate. Dùng giá trị tuyệt đối với OI/funding để score không chứa hướng.
- Baseline phải cùng symbol, source, window và seasonality bucket. Chỉ nhận mẫu có `observed_at` trước mẫu hiện tại và `available_at <= as_of`; mẫu future/invalid bị loại. Snapshot hiện tại phải qua giới hạn freshness riêng của metric.
- Mỗi metric dùng percentile mid-rank: `100 × (n_thấp_hơn + 0.5 × n_bằng) / n`. Gộp trung bình đều các component hợp lệ bằng Decimal precision 28, rounding `ROUND_HALF_EVEN`, không phụ thuộc Decimal context của caller.
- Tối thiểu 20 baseline samples mỗi metric. Hai/ba component cho score `DEGRADED`; đủ ba là `AVAILABLE`; dưới hai là `UNKNOWN` và score `None`. Missing không được thay bằng 0.
- Caller truyền max-age riêng cho từng metric; kết quả giữ formula version, coverage, missing reason, freshness và số baseline samples để replay.

## An toàn và quyền dữ liệu

Calculator không fetch network và không kiểm tra quyền nguồn. Chỉ adapter đã qua source-purpose gate mới được tạo input; vòng này không nối adapter và không đưa score vào `DecisionSnapshot`, PAPER hay execution. Đây là heuristic mô tả tương đối, chưa được đánh giá hiệu quả giao dịch và không phải tín hiệu hướng giá.

## Thứ tự thực hiện

1. Viết unit tests RED cho rank, scope, as-of, freshness, coverage, missingness, malformed input, tính bất biến khi đảo thứ tự input và độc lập Decimal context.
2. Thêm `domain/research/attention.py` với kiểu input/output bất biến và calculator deterministic.
3. Viết E2E offline/Compose guard dùng snapshot giả; chứng minh không có network/API/exchange call và không mở execution.
4. Đồng bộ WP05E docs/WBS glossary, implementation memory và project status; rà thêm scope/right-ownership.

## Kiểm thử

- `uv run pytest -q --tb=short tests/unit/test_attention_score.py`
- `uv run pytest -q -rs --tb=short tests/e2e/test_wp05_attention_score.py`
- Ruff, mypy liên quan và `git diff --check`.
