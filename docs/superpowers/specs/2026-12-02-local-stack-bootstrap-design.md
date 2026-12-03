# Thiết kế: một lệnh setup stack PAPER local

**Trạng thái:** Đã được người dùng duyệt ngày 02/12/2026
**Phạm vi đã chọn:** stack local, cấu hình và migration.
**Phương án làm việc:** script Python điều phối các bước hiện có.

## Mục tiêu

Từ checkout mới, người vận hành có thể dùng một lệnh để chuẩn bị cấu hình local an toàn, kiểm tra Docker Compose, dựng và chạy stack PAPER, rồi xác nhận các service nền, provisioning DB và Alembic migration đã hoàn tất.

Lệnh dự kiến:

```sh
uv run python scripts/setup_local.py
```

Các giá trị mặc định phải lấy từ `.env.example`, `compose.yaml` và các migration hiện có; không chép lại một bộ giá trị thứ hai trong script.

## Hiện trạng

- README hiện hướng dẫn chạy thủ công `scripts/prepare_local_secrets.py`, sau đó `docker compose --profile paper up -d --build`.
- `prepare_local_secrets.py` chỉ tạo secret hạ tầng còn thiếu, giữ nguyên tệp đã có, đặt quyền thư mục `0700` và tệp `0600`; Binance key/secret khởi tạo rỗng.
- Compose đã có `db-provisioner`, `migrator`, `mfa-volume-provisioner`, healthcheck và điều kiện chờ trước `admin-web`.
- `compose.yaml` ghim chế độ giao dịch các process PAPER. README tách riêng bootstrap Owner khỏi bước khởi động stack.

## Luồng đề xuất

1. Dùng thư mục làm việc hiện tại làm gốc repo; xác nhận có `compose.yaml` và `.env.example` trước mọi thay đổi. Nếu gọi lệnh từ nơi không phải repo, dừng với lỗi hướng dẫn.
2. Nếu `.env` chưa tồn tại, ghi `.env.example` vào tệp tạm quyền `0600`, flush/fsync rồi tạo liên kết đích độc quyền để không thay thế file được tạo đồng thời. Nếu thao tác ghi lỗi, dọn tệp tạm và không để lại `.env` dở dang. Nếu `.env` đã có, giữ nguyên byte và mode.
3. Gọi `prepare_local_secrets.py` bằng cùng Python interpreter. Chỉ bổ sung giá trị secret còn thiếu; giữ nguyên giá trị đã có, ép quyền thư mục/tệp về `0700`/`0600` và tạo lại `garage.env` từ khóa Garage hiện có; không in giá trị bí mật.
4. Chạy `docker compose --profile paper config --quiet`; nếu cấu hình không hợp lệ thì dừng trước khi tạo hoặc khởi động container.
5. Chạy `docker compose --profile paper up --detach --build` để dùng đúng topology PAPER đang được README hướng dẫn.
6. Theo dõi `docker compose --profile paper ps --all --format json` trong thời hạn hữu hạn; mỗi lần gọi nhận timeout bằng thời gian còn lại và trạng thái chỉ được chấp nhận nếu trả về trước deadline. Xác nhận các service chạy dài trong profile PAPER khỏe mạnh; `db-provisioner`, `migrator` và `mfa-volume-provisioner` kết thúc với mã 0. Nếu `up` lỗi, thử đọc một snapshot có timeout để chỉ ra service/exit code thất bại; nếu có lỗi hoặc hết hạn, báo service và trạng thái để người vận hành xem log. Không tự `down` để giữ nguyên bằng chứng lỗi.
7. Khi thành công, in URL local, lệnh xem log/dừng stack và nhắc rằng khởi tạo Owner/MFA là bước riêng theo README.

Tên project Compose có thể lấy theo cơ chế chuẩn của Compose (bao gồm `COMPOSE_PROJECT_NAME`); không tự xóa container, network, volume hay dữ liệu hiện có. Chỉ tạo tệp `.env` khi chưa có; không sửa file cấu hình đã được người vận hành tùy chỉnh. Helper secret giữ giá trị secret đã có nhưng chủ động chuẩn hóa quyền file theo chính sách hiện hành.

## Mặc định và ranh giới dữ liệu

- Mode là PAPER, theo cấu hình Compose hiện có.
- Tạo secret local ngẫu nhiên cần cho hạ tầng; các tệp Binance để trống và không gọi API sàn.
- Provision các role DB và áp migration hiện có lên `head` bằng service chuyên dụng.
- Không tạo Owner, workspace, trading account, bot, reviewer, dữ liệu QA hoặc dữ liệu nghiệp vụ mặc định. Owner phải đi qua luồng bootstrap có token/MFA; các seed kiểm thử hiện có tiếp tục là lệnh riêng.
- Không đổi schema, hạ migration, xoay/xóa secret hiện hữu, cài dependency, hoặc cấu hình môi trường production/live.

## Lỗi và an toàn khi chạy lại

- Các bước có thứ tự và fail-fast; lỗi được gắn với bước đang chạy và mã thoát của tiến trình con khi có.
- Có thể chạy lại sau khi sửa lỗi: `.env` đã tồn tại không bị ghi đè; giá trị secret đã có không bị xoay, nhưng helper chuẩn hóa quyền và dựng lại `garage.env`; provision role và migration tuân theo hành vi idempotent sẵn có của Compose, provisioner và Alembic.
- Không in nội dung `.env`, secret, command line chứa credential, hay log có thể làm lộ secret.
- Không tự động xóa tài nguyên khi setup thất bại. Hướng dẫn log dựa trên project name hiện hành.

## Kiểm chứng và nghiệm thu

- Unit test cho từ chối thư mục hiện tại không phải gốc repo trước khi ghi file, khởi tạo `.env` không để lại file dở dang khi lỗi và không ghi đè file xuất hiện đồng thời, parser từ chối dữ liệu sai kiểu, timeout giới hạn mỗi lần poll, chẩn đoán one-shot khi `up` lỗi, fail-fast và không đưa secret vào output.
- Compose E2E với project name riêng và bản sao tạm của source đã loại `.env*` (trừ `.env.example`), `.secrets`, `.git`, cache/venv; chỉ truyền biến Docker cần thiết, không chuyển biến credential từ tiến trình cha. Chạy setup từ DB/volume mới, ghi marker vào DB, chạy lại và xác nhận marker cùng container PostgreSQL vẫn còn; xóa marker trước `alembic check`; kiểm tra migration single-head/schema, PAPER mode và không có bản ghi `user_account`, workspace hoặc bot được seed.
- README thay các lệnh khởi động thủ công bằng lệnh setup một bước, đồng thời giữ chỉ dẫn Owner/MFA, log, dừng, backup và reset có chủ đích.
- Trước commit phải chạy unit và Compose E2E liên quan theo hướng dẫn repo; kết quả thật được ghi vào implementation memory và Itsaplan.

## Tham khảo đã kiểm tra

- Docker Compose `up`: <https://docs.docker.com/reference/cli/docker/compose/up/> — kiểm tra 02/12/2026; xác nhận cách detach, build và trạng thái của `--wait`.
- Docker Compose `ps`: <https://docs.docker.com/reference/cli/docker/compose/ps/> — kiểm tra 02/12/2026; `--format json` xuất JSON Lines, gồm service/state/health/exit code.
- Docker Compose `config`: <https://docs.docker.com/reference/cli/docker/compose/config/> — kiểm tra 02/12/2026; `--quiet` chỉ xác thực cấu hình.

## Các quyết định đã thống nhất

1. Dùng một script Python điều phối thay vì Make target hoặc service one-shot Compose.
2. Tạo `.env` từ `.env.example` khi thiếu; giữ nguyên file đã tồn tại.
3. Setup chỉ khởi tạo hạ tầng + role/schema; không seed Owner/workspace/bot hay fixture.
4. Theo dõi trạng thái tới khi service PAPER khỏe mạnh và các bước one-shot kết thúc thành công; không tự dọn tài nguyên khi lỗi.
