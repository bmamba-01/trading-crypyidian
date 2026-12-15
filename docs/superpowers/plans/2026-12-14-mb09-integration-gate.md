# MB-09 — Phân rã gate tích hợp cuối đa bot

## Vì sao cần tách

CRY-15 đang là issue tổng hợp chưa có subtask. Nhiều cấu phần đã có test riêng (migration/RLS, report, runtime, restore, security), nhưng chưa có một lượt acceptance cuối nối hai workspace, migration/data invariants và failure recovery. Đây là gap về bằng chứng tích hợp, không phải khẳng định các phần đã triển khai chưa có.

CRY-15 vẫn phụ thuộc MB-08/CRY-14. Các task mới ở Backlog; không đóng parent trước khi dependency và điều kiện release được xử lý.

## Task 1 — Migration trên snapshot đã khử định danh

**WBS:** `MB-09/Task1` · **Itsaplan:** CRY-545 · **Parent:** CRY-15

1. Tạo snapshot disposable có dữ liệu mẫu đa workspace/bot; chỉ dùng dữ liệu tổng hợp hoặc đã khử định danh.
2. Chạy expand → backfill → contract qua phiên bản ứng dụng/migration mục tiêu; ghi row counts, checksum, foreign-key/RLS invariants trước/sau.
3. Diễn tập rollback/restore trong môi trường cô lập; chứng minh không sửa nhầm volume production, không mất audit/ledger và không phục hồi secret.
4. Dùng test Compose, không dựa vào fake schema; lưu artifact đã khử dữ liệu nhạy cảm.

**Hoàn tất khi:** migration round-trip trên snapshot đại diện đạt; dữ liệu/hash invariants giải thích được; restore có số đo và cleanup đạt. Phối hợp CRY-269/510, không thay ticket backup/restore hiện có.

### Kết quả thực hiện 15/12/2026

- PostgreSQL Compose snapshot tổng hợp bao phủ hai workspace, ba account/bot và một account disabled; migration kiểm row counts, canonical SHA-256, foreign keys, RLS theo workspace, audit hash-chain, PAPER ledger/checkpoint, legacy normalization, downgrade guard và provisioner role guard. Backfill toàn cục ở ba migration được sửa để nới `FORCE RLS` tạm thời và bật lại ngay trong transaction.
- Backup mã hóa và restore được diễn tập trên Compose project/database riêng với dữ liệu tổng hợp; snapshot hai workspace (2 hàng/bảng chính) giữ nguyên checksum/audit/PAPER ledger, FK không vi phạm, RLS được kiểm từng bảng, `alembic check` đạt, RPO/RTO trong ngưỡng 900/300 giây, passphrase sai bị từ chối và tài nguyên Compose được dọn sạch.
- Kiểm chứng cuối: unit **8 passed / 0 skipped**; `tests/e2e/test_multibot_migration.py` **1 passed / 110.45s / 0 skipped**; `tests/e2e/test_ops07c_backup_restore_drill_postgres_e2e.py` **1 passed / 46.70s / 0 skipped**; Ruff check + format check đạt. Chi tiết migration và giới hạn nằm trong `docs/implementation/implementation-memory.md`.
- Task 1 chỉ hoàn tất trong phạm vi snapshot tổng hợp/Compose; chưa thay thế OPS07C drill trên topology thật và không đóng CRY-15. Task 2 và Task 3 vẫn mở theo dependency hiện hữu.

## Task 2 — Lát E2E hai workspace, hai bot, hai account

**WBS:** `MB-09/Task2` · **Itsaplan:** CRY-546 · **Parent:** CRY-15

1. Dựng hai workspace độc lập, mỗi workspace có hai bot/account với grants khác nhau.
2. Chạy một hành trình đại diện qua settings → market/replay → PAPER decision/ledger → report/chart/Admin; xác nhận actor, workspace, bot, account và version lineage.
3. Thử đọc/ghi chéo qua API, Admin Web và worker principal; trả `404/403` phù hợp, không lộ dữ liệu qua export, cache, cursor hay log.
4. Chạy song song cùng symbol và cùng thời điểm để phát hiện leakage, account cross-link, duplicate execution hoặc reservation collision.

**Hoàn tất khi:** E2E PostgreSQL trên composition thật chứng minh đúng quyền/lineage và không cross-tenant; không dùng mock cho ranh giới DB/RLS.

### Kết quả thực hiện 15/12/2026

- Fixture quyết định dựng workspace A (ba bot/account, trong đó A3 thiếu published config) và workspace B (hai bot/account), với grants khác nhau giữa workspace; E2E kiểm settings/config → PAPER decision/job/outbox → audit, idempotency, RLS theo principal runtime thật và Admin Web không có quyền SELECT raw ledger.
- Kết hợp E2E báo cáo dùng PAPER ledger thật để kiểm bot/workspace filter, reconciliation, export và config lineage; Live/chart/Admin kiểm cross-workspace và quyền theo grant; risk E2E kiểm concurrency/reservation. Các test chạy Compose/PostgreSQL, fixture tổng hợp, không mock DB/RLS.
- Unit liên quan **188 passed / 0 skipped**; decision **1 passed / 45.86s**, reports **1 passed / 55.97s**, Live/chart/Admin **4 passed / 308.73s**, risk/concurrency **1 passed / 84.40s**, 0 skipped. Ruff check/format và `git diff --check` đạt.
- Đây là acceptance matrix gồm các E2E chuyên biệt, chưa phải một kịch bản đơn chạy đồng thời mọi trang/endpoint. Chưa bao gồm fault/load/recovery đa tiến trình hoặc topology triển khai ngoài local; các mục này thuộc CRY-547. CRY-546 không đóng CRY-15.

## Task 3 — Failure, tải và phục hồi đa tiến trình

**WBS:** `MB-09/Task3` · **Itsaplan:** CRY-547 · **Parent:** CRY-15 · **Phụ thuộc:** CRY-545 và CRY-546

1. Fault matrix: DB restart, lease loss, stale/missing equity, market/source outage, scheduler backlog, worker restart giữa commit, duplicate/out-of-order event.
2. Kiểm tính fail-closed của entry và quyền; UNKNOWN giữ reservation; protective exit/reconcile không bị tắt bởi lỗi UI/Telegram.
3. Chạy concurrency/load có trần, đo queue lag, recovery time và dữ liệu thiếu; kiểm tra cleanup sau mỗi fault.
4. Nối incident/runbook và regression assertion; không dùng throughput test để nới hard caps.

**Hoàn tất khi:** lỗi tạo trạng thái/reason có thể quan sát và khôi phục theo runbook; không có trade/reservation/event trùng hoặc quyền vượt scope.

### Kết quả thực hiện 15/12/2026

- Fault matrix đối chiếu bằng test hiện hành: PostgreSQL restart thật trong khi runtime giữ vị thế PAPER; mất lease/fencing; thiếu hoặc stale equity; nến/source stale và quyền nguồn hết hạn; backlog scheduler; restart giữa submit/ACK dẫn tới `UNKNOWN`; duplicate/out-of-order fill; UI/Telegram outage. Các ca kiểm tra entry fail-closed, reservation giữ đúng trạng thái, protection/reconcile, workspace scope, audit và cleanup.
- `tests/e2e/test_mb09_database_restart_recovery.py` dừng PostgreSQL thật rồi khởi động lại trên Compose; `/health/ready` chuyển 503 với `DATABASE_UNAVAILABLE`, sau đó hồi về ready cho hai account. Đo thực tế: phát hiện **0,556 giây**, readiness hồi phục **0,496 giây**; trade mở, reservation `TRANSFERRED`, intent và checkpoint giữ nguyên; exchange execution vẫn bị tắt.
- Scheduler E2E tạo bốn lịch quá hạn; khi chạm trần không dispatch, sau đó chỉ dispatch tối đa một lịch mỗi tick, không mất/trùng slot. Queue lag cao nhất **960 giây**; với tick mô phỏng 60 giây, cửa sổ xả backlog là **180 giây**. Thời gian xử lý logic trong test là 0,000056 giây và không được hiểu là throughput production.
- Phát hiện bảo mật: readiness signal-worker từng đưa workspace UUID vào `pending`/`reasons`. API nay chỉ trả component chung và số worker lỗi (`operational_alert_workers`), giữ 503 khi bất kỳ worker bắt buộc nào chưa sẵn sàng; unit xác nhận UUID và mã lỗi tùy biến không xuất hiện trong body.
- Điều chỉnh regression fixture theo contract hiện tại: cấu hình CRY-490 và worker map; WP-07 seed/update bằng provisioner vì RLS; seed 606/605 nến theo ngưỡng warm-up hiện hành; truyền `chat_id` cho throttle; bỏ hardcode Alembic head cũ. Race control chạy trong Compose resource override tạm thời (1 GiB) vì probe thật bị OOM `137` trong giới hạn 128 MiB của provisioner; override chỉ áp dụng cho test và được dọn sau test.
- Unit liên quan: **118 passed / 0 skipped**. Ma trận ban đầu có **15 passed, 4 failed**; cả bốn failure đã điều tra và chạy lại riêng đều pass: lease **1/129,55s**, control race **1/130,69s**, outbox/archive **1/73,00s**, WP-07 producer **1/63,81s**. Thêm lần chạy cuối DB restart + scheduler **2 passed/55,23s**, scheduler E2E sau khi bổ sung đo backlog **1 passed/16,56s**. Không còn failure/skip chưa điều tra trong phạm vi này.
- Ruff check/format trên 10 file và `git diff --check` đạt. Mypy thông thường ghi một lỗi `no-redef` có sẵn trong `app.py` (`outbox_archive_task`, dòng 364/794, ngoài phần sửa); chạy `mypy --disable-error-code=no-redef src/trading_bot/app.py` đạt.
- **Giới hạn:** bằng chứng là fixture synthetic trên PAPER/Compose; source outage được đại diện bằng nguồn/nến stale và quyền hết hạn, không gọi nguồn ngoài; scheduler backlog mô phỏng nhịp 60 giây, không phải benchmark tải production. Không bật execution thật và không đóng parent CRY-15.

## Phạm vi đã được cover riêng

Không tạo bản sao cho security review/supply chain (CRY-105/271), backup/restore (CRY-269), suite hồi quy hiện hành (CRY-510), WP-03 Demo và WP-07F. MB-09 chỉ kiểm lại các ranh giới này trong một acceptance tổng hợp và mở follow-up nếu phát hiện lỗi mới.

## Quy tắc đóng

Chạy unit và Compose E2E liên quan trên current `dev`, không skip/flaky chưa điều tra; ghi commit/test/evidence vào memory và Itsaplan. MB-08 còn chặn hoặc thiếu bằng chứng thì để CRY-15 mở. Review độc lập phải ghi finding/owner/priority, không tự cấp quyền Live.
