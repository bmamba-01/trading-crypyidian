# Kế hoạch triển khai: setup stack PAPER local

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Cung cấp một lệnh idempotent để chuẩn bị cấu hình local, khởi chạy stack PAPER hiện có và xác nhận provisioning/migration hoàn tất.

**Architecture:** `scripts/setup_local.py` chỉ chạy từ repo hiện tại; ghi `.env` vào tệp tạm quyền `0600` rồi liên kết đích độc quyền, gọi secret preparer hiện có, xác thực Compose, chạy `up --detach --build`, rồi đọc JSON Lines từ `compose ps --all` với timeout không vượt deadline. Nếu `up` lỗi, lấy một snapshot có timeout để chẩn đoán migration/service. Không thêm service, schema, dependency hoặc luồng seed tài khoản.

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
- Lỗi trước khi công bố `.env`: không được để lại file đích rỗng hoặc tệp tạm.
- Gọi script ngoài repo: phải từ chối trước khi tạo `.env`, secret hoặc chạy tiến trình con.
- Compose trả JSON rỗng, thiếu service hoặc JSON Lines lỗi: không được báo thành công; test phải chỉ ra timeout/lỗi trạng thái có tên service.
- Một lần `compose ps` bị treo: timeout của subprocess không được vượt deadline setup; snapshot healthy trả về sau deadline vẫn phải bị từ chối.
- One-shot service kết thúc non-zero: không được nhầm với service đang chạy hoặc healthy; test riêng kiểm tra `ExitCode`.
- `compose up` dừng vì dependency migration lỗi: thử đọc snapshot có thời hạn và báo tên/mã lỗi service nếu có.
- Lệnh Compose lỗi trước bước start: test chứng minh chuỗi dừng tại đúng bước và output không chứa nội dung cấu hình/secret.
- Chạy lại cùng project: E2E xác nhận PostgreSQL container/volume giữ nguyên và không có bản ghi tenant/bot tự seed.
- Ghi marker vào DB trước khi chạy setup lần hai, đọc lại sau đó rồi xóa trước `alembic check`; kiểm tra `user_account` cũng rỗng để bảo đảm không tạo Owner mặc định.
- E2E chỉ dùng bản sao tạm đã loại `.env*` thật (trừ `.env.example`) và `.secrets`; môi trường con chỉ nhận biến Docker được allowlist.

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
- `ensure_local_env(repo_root: Path) -> bool`: ghi `.env.example` vào tệp tạm quyền riêng tư rồi liên kết đích độc quyền; trả `True` nếu tạo mới, `False` nếu đã tồn tại.
- `ComposeServiceState` lưu `state`, `health`, `exit_code`; `read_compose_services(output: str) -> dict[str, tuple[ComposeServiceState, ...]]` đọc JSON Lines và gom nhiều container cùng service để hỗ trợ scale.
- `check_local_services(services: dict[str, tuple[ComposeServiceState, ...]]) -> ServiceAssessment`: đánh giá đủ service PAPER; trả trạng thái ready, lỗi kết thúc non-zero và service đang chờ. Mọi instance chạy dài phải healthy; mọi one-shot phải exited 0.
- `run_setup(repo_root: Path, *, runner: Callable[..., CompletedProcess[str]], sleep: Callable[[float], None], timeout_seconds: int = 300, poll_seconds: float = 2.0) -> None`: điều phối các subprocess theo thứ tự, polling hữu hạn, ném `SetupError` có bước/service nhưng không mang stdout/stderr bí mật.
- `main() -> int`: dùng thư mục làm việc hiện tại làm root, từ chối trước tác dụng phụ nếu không phải repo; trả 0 khi xong, 1 khi setup lỗi có xử lý.

- [x] **Step 1: Viết test đỏ trước** trong `tests/unit/test_setup_local.py` và `tests/e2e/test_local_setup.py`.

Unit test bắt buộc:

```python
def test_ensure_local_env_copies_template_once_with_private_mode(tmp_path): ...
def test_ensure_local_env_preserves_existing_bytes_and_mode(tmp_path): ...
def test_ensure_local_env_does_not_overwrite_file_created_during_race(tmp_path): ...
def test_ensure_local_env_cleans_temporary_file_after_write_error(tmp_path, monkeypatch): ...
def test_read_compose_services_parses_json_lines_and_rejects_invalid_lines(): ...
def test_read_compose_services_rejects_wrong_health_and_exit_code_types(): ...
def test_check_local_services_requires_all_paper_services_and_successful_one_shots(): ...
def test_run_setup_orders_prepare_config_up_and_status_checks(tmp_path, monkeypatch): ...
def test_run_setup_refuses_root_without_compose_before_writing_env(tmp_path): ...
def test_main_uses_current_directory_and_refuses_outside_repo(tmp_path, monkeypatch): ...
def test_run_setup_stops_before_up_when_config_validation_fails(tmp_path, monkeypatch): ...
def test_run_setup_reports_failed_migrator_after_compose_up_error(tmp_path, monkeypatch): ...
def test_run_setup_times_out_with_missing_or_unhealthy_service(tmp_path, monkeypatch): ...
def test_run_setup_bounds_compose_ps_timeout_and_names_waiting_services(tmp_path, monkeypatch): ...
def test_run_setup_rejects_ready_snapshot_returned_after_deadline(tmp_path, monkeypatch): ...
def test_setup_error_never_includes_compose_output_or_secret(tmp_path, monkeypatch): ...
```

E2E `test_local_setup_creates_paper_stack_and_is_idempotent` dùng bản sao repo tạm không chứa `.env*` (trừ `.env.example`), `.secrets`/`.git`, allowlist biến Docker từ tiến trình cha, `COMPOSE_PROJECT_NAME` riêng và `TRADING_BOT_WEB_PORT` lấy qua socket cổng tạm; helper tạo secret chỉ cho test. Ca E2E xác nhận lần đầu tạo schema, ghi marker DB và đọc lại sau lần setup thứ hai, giữ nguyên PostgreSQL container, xóa marker trước Alembic check, kiểm `heads/current` có đúng một head, không có drift, mọi `TRADING_BOT_TRADING_MODE` là `PAPER`, và `user_account`/`workspace`/`bot_instance` đều rỗng.

- [x] **Step 2: Chạy unit test để xác nhận RED.**

Run: `uv run pytest tests/unit/test_setup_local.py -q --tb=short`

Expected: FAIL vì module/interface chưa tồn tại.

- [x] **Step 3: Viết `scripts/setup_local.py`.** Ghi `.env.example` vào tệp tạm `0600`, flush/fsync rồi dùng hard link độc quyền để không ghi đè khi có race; gọi `prepare_local_secrets.py` bằng `sys.executable`; gọi Compose bằng list argv, không dùng shell; tách lỗi theo bước; giới hạn mỗi lượt poll theo deadline; không in stdout/stderr con.

- [x] **Step 4: Chạy unit test và lặp RED → GREEN đến khi toàn bộ ca pass.**

Run: `uv run pytest tests/unit/test_setup_local.py -q --tb=short`

Expected: toàn bộ test unit mới pass, không có skip.

- [x] **Step 5: Chạy Compose E2E đã viết ở Step 1; sửa setup/test đến khi đạt.** Project name ngẫu nhiên; chọn host port trống qua fixture; teardown chỉ `down --volumes` đúng project tạm do test tạo. So sánh PostgreSQL container ID, ghi/đọc marker DB qua hai lần chạy, xóa marker trước migration check và xác nhận không có seed Owner/workspace/bot.

Run: `uv run pytest tests/e2e/test_local_setup.py -q -rs --tb=short`

Expected: 1 passed, 0 skipped; `alembic heads/current` cùng một head; `alembic check` không có diff; trạng thái service mong đợi đạt; `user_account`/`workspace`/`bot_instance` không có seed.

- [x] **Step 6: Cập nhật runbook/tài liệu.** README đưa lệnh setup một bước vào phần PAPER local; giữ Owner/MFA là bước riêng; ghi lệnh log/dừng/backup/reset rõ ràng. WP-01B thêm mục LocalBootstrap và tiêu chí chạy lại an toàn. Cập nhật project-status và memory, bao gồm URL/ngày tham khảo Docker Compose đã lưu trong spec, command/kết quả test, lỗi thực tế, giới hạn còn lại và không có migration mới.

- [x] **Step 7: Đọc lại design, plan, memory, diff và chạy kiểm tra chất lượng.**

Run: `uv run ruff check scripts/setup_local.py tests/unit/test_setup_local.py tests/e2e/test_local_setup.py`

Run: `uv run ruff format --check scripts/setup_local.py tests/unit/test_setup_local.py tests/e2e/test_local_setup.py`

Run: `uv run mypy scripts/setup_local.py`

Run: `git diff --check`

Expected: mọi lệnh đạt; memory phản ánh đúng output cuối; không có secret hoặc tệp `.env`/`.secrets` bị stage.

- [x] **Step 8: Commit trên nhánh `codex/local-stack-bootstrap` sau khi Step 4, Step 5 và Step 7 đạt.** Không merge/push trong plan này.
