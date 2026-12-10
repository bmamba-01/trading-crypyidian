# CRY-462 — Ranh giới secret Live và egress

**Ngày:** 10/12/2026  
**Trạng thái:** kế hoạch cho phần có thể triển khai; lựa chọn provider/IP production chờ Owner.

## Phạm vi đã chốt

- Thêm hợp đồng `SecretProvider` và kiểu tham chiếu/lease có ràng buộc venue, môi trường, account, endpoint và thời hạn.
- Chỉ process role `execution-gateway` ở `LIVE` mới được phân giải tham chiếu Binance USDⓈ-M `LIVE`.
- Fail closed khi sai role/mode/scope/host, lease hết hạn/thu hồi, thiếu credential hoặc provider lỗi; không có fallback PAPER/Demo.
- Không lộ API key, secret, signature, reference nhạy cảm hoặc lỗi provider trong repr/log/exception.
- Kiểm tra Compose production chỉ cấp secret và exchange egress cho `execution-gateway`; mọi test dùng secret giả, không khởi động kết nối Binance.
- Các mạng ingress/source/exchange phải là external network do Owner cung cấp; Compose không tự thực thi destination firewall hay allowlist IP.
- Giữ `TRADING_BOT_LIVE_DISPATCH_LOCKED=true`; không cấu hình key, IP hay provider production thay Owner.

## Quyết định có chủ ý

Hồ sơ triển khai hiện chưa chỉ định nền tảng production hoặc IP egress cố định. Vì vậy vòng này chỉ thêm contract/provider port và test bằng fake; không chọn Vault/KMS/nhà cung cấp cloud, không coi bind-mount file host hiện có là lựa chọn production đã duyệt, và không tạo adapter production cụ thể. Ticket sẽ còn chờ Owner chốt provider cùng IP trước khi áp cấu hình thật.

## Thứ tự thực hiện

1. Viết unit test fail-first cho resolve thành công và các trường hợp role/mode/provider/reference/lease/scope/host bị từ chối.
2. Viết Compose E2E fail-first xác nhận gateway là service duy nhất nhận secret Binance và network egress, trạng thái mặc định vẫn PAPER/locked.
3. Cài kiểu reference, lease, protocol, resolver fail-closed; buộc gateway LIVE chỉ nhận credential đi qua resolver đã kiểm tra.
4. Cập nhật hướng dẫn kiểm kê/xoay vòng và module WP-03 để ghi rõ provider production chưa được Owner chọn.
5. Chạy focused unit, Compose E2E, lint/type liên quan và `git diff --check`; cập nhật rồi đọc lại implementation memory.

## Kiểm thử bắt buộc

- `uv run pytest -q --tb=short tests/unit/test_live_secret_boundary.py tests/unit/test_exchange_gateway_boundary.py tests/unit/test_wp03_demo_gateway_and_rest.py`
- `uv run pytest -q -rs --tb=short tests/e2e/test_live_gateway_egress_e2e.py tests/e2e/test_live_production_compose.py`
- `uv run ruff check ...`, `uv run ruff format --check ...`, `git diff --check`.

## Việc còn phụ thuộc Owner

- Chọn nền tảng triển khai và secret manager/provider được hỗ trợ.
- Cung cấp/duyệt IP egress cố định trước khi thêm allowlist key Binance.
- Cài và cung cấp bằng chứng host firewall/network policy cho external networks; network Compose không tự bảo vệ khỏi truy cập Internet khác.
- Tạo key tối thiểu quyền, xác nhận không có quyền withdrawal/transfer; không thực hiện trong vòng code này.
