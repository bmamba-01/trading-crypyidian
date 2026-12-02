# Kế hoạch triển khai: setup stack PAPER local

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Cung cấp một lệnh idempotent để chuẩn bị cấu hình local, khởi chạy stack PAPER hiện có và xác nhận provisioning/migration hoàn tất.

**Architecture:** `scripts/setup_local.py` dùng thư viện chuẩn Python để tạo `.env` độc quyền từ `.env.example`, gọi secret preparer hiện có, xác thực Compose, chạy `up --detach --build`, rồi đọc JSON Lines từ `compose ps --all` đến khi trạng thái mong đợi đạt hoặc hết hạn. Không thêm service, schema, dependency hoặc luồng seed tài khoản.

**Tech Stack:** Python 3.14, `subprocess`, `pathlib`, Docker Compose V2, `pytest`, Compose PostgreSQL E2E hiện có.

**Spec:** `docs/superpowers/specs/2026-12-02-local-stack-bootstrap-design.md`

## Global Constraints

- Lệnh vận hành là `uv run python scripts/setup_local.py`; stack phải luôn dùng `--profile paper`.
- Nếu `.env` thiếu, tạo độc quyền từ `.env.example` với mode `0600`; nếu đã có thì giữ nguyên byte và mode. Secret giữ nguyên giá trị nhưng helper chuẩn hóa quyền file/thư mục và dựng lại `garage.env`.
- Secret được tạo bởi `scripts/prepare_local_secrets.py`; không xoay giá trị hiện có, chuẩn hóa quyền 0700/0600 và dựng lại `garage.env`; không in secret; Binance key/secret mới để trống.
- Phải kiểm tra Compose config trước `up`; setup fail-fast và không tự dừng/xóa volume, network, container hoặc dữ liệu.
- Thành công chỉ khi service dài hạn trong topology PAPER khỏe mạnh và `db-provisioner`, `migrator`, `mfa-volume-provisioner` đều thoát mã 0.
- Không tạo Owner, workspace, bot, tài khoản, reviewer hoặc fixture; không tạo/đổi migration; không thêm dependency.
- Hướng dẫn/comment/docstring bằng tiếng Việt; định danh Python bằng tiếng Anh.
- Trước commit, chạy unit + Compose E2E không skip; cập nhật và đọc lại `implementation-memory.md`.

## Review Focus

- `.env` được tạo đồng thời bởi một tiến trình khác: test phải chứng minh thao tác tạo độc quyền không ghi đè tệp đã xuất hiện.
- Gọi script ngoài repo: phải từ chối trước khi tạo `.env`, secret hoặc chạy tiến trình con.
- Compose trả JSON rỗng, thiếu service hoặc JSON Lines lỗi: không được báo thành công; test phải chỉ ra timeout/lỗi trạng thái có tên service.
- One-shot service kết thúc non-zero: không được nhầm với service đang chạy hoặc healthy; test riêng kiểm tra `ExitCode`.
- Lệnh Compose lỗi trước bước start: test chứng minh chuỗi dừng tại đúng bước và output không chứa nội dung cấu hình/secret.
- Chạy lại cùng project: E2E xác nhận PostgreSQL container/volume giữ nguyên và không có bản ghi tenant/bot tự seed.

---

### Task 1: [WP-01B/LocalBootstrap] Điều phối setup PAPER local

**Ticket:** `CRY-497`
**Files:**
- Create: `scripts/setup_local.py`
- Test: `tests/unit/test_setup_local.py`
- Test: `tests/e2e/test_local_setup.py`
- Modify: `README.md`
- Modify: `docs/implementation/01-foundation-database.md`
- Modify: `docs/implementation/project-status.md`
- Modify: `docs/implementation/implementation-memory.md`
- Modify: `docs/superpowers/specs/2026-12-02-local-stack-bootstrap-design.md`

**Interfaces:**
- `ensure_local_env(repo_root: Path) -> bool`: tạo `.env` từ `.env.example` bằng tạo file độc quyền; trả `True` nếu tạo mới, `False` nếu đã tồn tại.
- `ComposeServiceState` lưu `state`, `health`, `exit_code`; `read_compose_services(output: str) -> dict[str, tuple[ComposeServiceState, ...]]` đọc JSON Lines và gom nhiều container cùng service để hỗ trợ scale.
- `check_local_services(services: dict[str, tuple[ComposeServiceState, ...]]) -> ServiceAssessment`: đánh giá đủ service PAPER; trả trạng thái ready, lỗi kết thúc non-zero và service đang chờ. Mọi instance chạy dài phải healthy; mọi one-shot phải exited 0.
- `run_setup(repo_root: Path, *, runner: Callable[..., CompletedProcess[str]], sleep: Callable[[float], None], timeout_seconds: int = 300, poll_seconds: float = 2.0) -> None`: điều phối các subprocess theo thứ tự, polling hữu hạn, ném `SetupError` có bước/service nhưng không mang stdout/stderr bí mật.
- `main() -> int`: gọi `run_setup` với root theo vị trí file; trả 0 khi xong, 1 khi setup lỗi có xử lý.

- [x] **Step 1: Viết test đỏ trước** trong `tests/unit/test_setup_local.py` và `tests/e2e/test_local_setup.py`.

Unit test bắt buộc:

```python
def test_ensure_local_env_copies_template_once_with_private_mode(tmp_path): ...
def test_ensure_local_env_preserves_existing_bytes_and_mode(tmp_path): ...
def test_ensure_local_env_does_not_overwrite_file_created_during_race(tmp_path): ...
def test_read_compose_services_parses_json_lines_and_rejects_invalid_lines(): ...
def test_check_local_services_requires_all_paper_services_and_successful_one_shots(): ...
def test_run_setup_orders_prepare_config_up_and_status_checks(tmp_path, monkeypatch): ...
def test_run_setup_refuses_root_without_compose_before_writing_env(tmp_path): ...
def test_run_setup_stops_before_up_when_config_validation_fails(tmp_path, monkeypatch): ...
def test_run_setup_times_out_with_missing_or_unhealthy_service(tmp_path, monkeypatch): ...
def test_setup_error_never_includes_compose_output_or_secret(tmp_path, monkeypatch): ...
```

E2E `test_local_setup_creates_paper_stack_and_is_idempotent` dùng `COMPOSE_PROJECT_NAME` riêng và `TRADING_BOT_WEB_PORT` lấy qua socket cổng tạm; không dùng secret dịch vụ/live key. Ca E2E xác nhận lần đầu tạo schema, lần hai giữ nguyên PostgreSQL container, `alembic heads/current` có đúng một head, `alembic check` không phát hiện drift, mọi `TRADING_BOT_TRADING_MODE` trong Compose config là `PAPER`, và bảng `workspace`/`bot_instance` không có seed.

- [x] **Step 2: Chạy unit test để xác nhận RED.**

Run: `uv run pytest tests/unit/test_setup_local.py -q --tb=short`

Expected: FAIL vì module/interface chưa tồn tại.

- [x] **Step 3: Viết `scripts/setup_local.py`.** Dùng `os.open(..., O_CREAT | O_EXCL, 0o600)` cho `.env` để không ghi đè khi có race; gọi `prepare_local_secrets.py` bằng `sys.executable`; gọi Compose bằng list argv, không dùng shell; tách lỗi theo bước; poll JSON Lines đến timeout; không in stdout/stderr con.

- [x] **Step 4: Chạy unit test và lặp RED → GREEN đến khi toàn bộ ca pass.**

Run: `uv run pytest tests/unit/test_setup_local.py -q --tb=short`

Expected: toàn bộ test unit mới pass, không có skip.

- [x] **Step 5: Chạy Compose E2E đã viết ở Step 1; sửa setup/test đến khi đạt.** Project name ngẫu nhiên; chọn host port trống qua fixture; teardown chỉ `down --volumes` đúng project tạm do test tạo. So sánh PostgreSQL container ID giữa hai lần chạy.

Run: `uv run pytest tests/e2e/test_local_setup.py -q -rs --tb=short`

Expected: 1 passed, 0 skipped; `alembic heads/current` cùng một head; `alembic check` không có diff; trạng thái service mong đợi đạt; không có dữ liệu workspace/bot seed.

- [x] **Step 6: Cập nhật runbook/tài liệu.** README đưa lệnh setup một bước vào phần PAPER local; giữ Owner/MFA là bước riêng; ghi lệnh log/dừng/backup/reset rõ ràng. WP-01B thêm mục LocalBootstrap và tiêu chí chạy lại an toàn. Cập nhật project-status và memory, bao gồm URL/ngày tham khảo Docker Compose đã lưu trong spec, command/kết quả test, lỗi thực tế, giới hạn còn lại và không có migration mới.

- [x] **Step 7: Đọc lại design, plan, memory, diff và chạy kiểm tra chất lượng.**

Run: `uv run ruff check scripts/setup_local.py tests/unit/test_setup_local.py tests/e2e/test_local_setup.py`

Run: `uv run ruff format --check scripts/setup_local.py tests/unit/test_setup_local.py tests/e2e/test_local_setup.py`

Run: `uv run mypy scripts/setup_local.py`

Run: `git diff --check`

Expected: mọi lệnh đạt; memory phản ánh đúng output cuối; không có secret hoặc tệp `.env`/`.secrets` bị stage.

- [x] **Step 8: Commit trên nhánh `codex/local-stack-bootstrap` sau khi Step 4, Step 5 và Step 7 đạt.** Không merge/push trong plan này.
