# Thiết kế SEC-21 — Phê duyệt độc lập cho thay đổi tăng rủi ro

**Ticket:** CRY-140 · SEC-21

**Trạng thái:** Đã được người dùng duyệt ngày 26/11/2026; triển khai sẽ đi qua implementation plan và các ticket con CRY-470…CRY-477.

**Ngày:** 26/11/2026

## 1. Mục tiêu

Tạo một nguồn phê duyệt dùng chung cho các thay đổi cấu hình và hành động nhạy cảm, bảo đảm người lập và người duyệt là hai người khác nhau. Phê duyệt phải ràng buộc vào đúng workspace/bot/account/environment, hành động, phiên bản và payload; không được bỏ qua bằng đường publish khác hoặc phát lại sau khi dùng.

CRY-140 đóng khoảng trống hiện tại: settings đã có luồng `PROPOSED → APPROVED`, nhưng publish vẫn nhận `DRAFT`; bot overlay và một số luồng risk có thể publish mà không đi qua checker. CRY-460 sẽ dùng cùng hợp đồng này để hoàn tất ma trận quyền cho hành động Live.

## 2. Mục tiêu, ngoài phạm vi và ràng buộc

### Mục tiêu

- Dùng `approval_request` làm ledger chuẩn duy nhất cho yêu cầu, quyết định và tiêu thụ phê duyệt.
- Chặn maker tự duyệt bằng kiểm tra ứng dụng **và** invariant ở PostgreSQL.
- Chặn thay payload, đổi phiên bản, hết hạn, phát lại, thu hồi quyền và tranh chấp đồng thời.
- Tích hợp luồng settings, risk profile, bot overlay, strategy/universe, cấp role/grant, release sau kill, bật môi trường sàn và flatten Live.
- Giữ pause/kill entry và thay đổi giảm rủi ro ở fast path; chúng không chờ checker.
- Phân quyền theo loại hành động. Owner không có đường bỏ qua quy trình; thao tác Owner cũng cần checker khác.

### Ngoài phạm vi

- Bật Live, tạo/nhập API key, xác nhận pháp lý/tài khoản, chuyển vốn hoặc gửi lệnh thật.
- Tự động phê duyệt bởi AI, strategy, service account hoặc process runtime.
- Telegram approval, break-glass flatten trong ứng dụng, nhiều checker trên một yêu cầu, và thay đổi role/OIDC tổng thể.
- Thiết kế lại SEC-20. Phê duyệt chỉ gọi lại Action Challenge hiện có để xác thực quyết định của checker.

### Ràng buộc

- Mặc định từ chối nếu không xác định được hướng rủi ro hoặc quyền checker.
- Phê duyệt chỉ có hiệu lực một lần, hết hạn và bị vô hiệu hóa nếu resource/payload thay đổi.
- Không chấp nhận `requested_by`, `decided_by`, `approved_by`, workspace hay payload hash do client tự khai làm căn cứ tin cậy.
- Không tự chọn vốn, leverage hay risk cap. Đây là giá trị do Risk Owner cung cấp và phê duyệt ở luồng cấu hình.

## 3. Các hướng đã cân nhắc

| Hướng | Cách làm | Đánh đổi |
| --- | --- | --- |
| A — `approval_request` làm ledger chuẩn | Mở rộng bảng sẵn có bằng action, scope, version/hash, expiry và trạng thái; mọi route nhạy cảm dùng cùng service. | Cần migration, repository, permission/action map và chỉnh nhiều luồng; bù lại không tạo các cơ chế duyệt song song. |
| B — Giữ duyệt gắn trong từng version | Mở rộng `PROPOSED/APPROVED` cho settings, tạo trường riêng tương tự cho bot/risk/member/runtime. | Ít thay đổi ban đầu ở settings, nhưng mỗi module có state machine riêng; dễ có route bỏ sót và khó kiểm tra duyệt cho hành động không phải version. |

**Quyết định thiết kế:** chọn Hướng A. Ticket đã chỉ định dùng `approval_request`; nghiên cứu bảo mật cũng đề xuất hash, version, expiry và DB state guard. Việc có nhiều domain khác nhau (version cấu hình, role, runtime action và flatten) khiến Hướng B tiếp tục để lại các đường duyệt không đồng nhất.

## 4. Phạm vi bắt buộc qua checker

Mỗi yêu cầu chỉ duyệt một hành động trên một scope. Server xác định nhóm action từ route/use case và đối tượng hiện hành; client không được tùy chọn một action yếu hơn để dùng cho cùng mutation.

| Nhóm hành động | Maker được tạo yêu cầu | Capability checker → role | Quy tắc |
| --- | --- | --- | --- |
| Publish/rollback tăng risk ở workspace settings, risk profile hoặc bot overlay | Phải qua mutation permission hiện tại của module; thiết kế không tự cấp quyền ghi mới. Risk-profile dùng Owner/Risk Admin; cấu hình/overlay theo quyền hiện hành. | `approval:risk:decide` → Owner, Risk Admin | So sánh với version hiệu lực; `UNKNOWN` coi như tăng risk. Thay đổi root settings risk giữ cả hai permission hiện cần. |
| Strategy release/universe trên DEMO hoặc LIVE | Owner theo route/service hiện hành; CRY-140 không mở rộng quyền publish cho Strategy Admin. | `approval:strategy_live:decide` → Owner, Risk Admin | Mọi publish/retire ở DEMO/LIVE cần checker, kể cả khi hệ thống không chứng minh được mức rủi ro thấp hơn. PAPER theo phân loại tăng/giảm/không đổi. |
| Cấp role hoặc BotGrant làm tăng quyền hiệu lực | Owner theo policy hiện có | `approval:member_role:decide` → Owner | Gồm cấp/chuyển sang role có quyền ghi, risk, vận hành, duyệt hoặc quản lý secret. Thu hồi quyền được áp dụng ngay. |
| Resume/release workspace hoặc bot sau kill/circuit breaker | Owner hoặc Risk Admin theo quyền hiện hành | `approval:workspace_release:decide` → Owner, Risk Admin | Phải kiểm lại nguyên nhân kill, trạng thái account và resource version ngay lúc tiêu thụ. |
| Gắn account hoặc nâng environment lên DEMO | Owner | `approval:environment_demo:decide` → Owner, Risk Admin | Không tạo adapter/credential; chỉ bảo vệ mutation cấu hình khi module đó được xây. |
| Nâng environment lên LIVE | Owner | `approval:environment_live:decide` → Owner | Hai Owner khác nhau; mọi điều kiện readiness ngoài SEC-21 vẫn phải đạt. |
| Flatten trên LIVE | Owner theo route/service hiện hành | `approval:flatten_live:decide` → Owner, Risk Admin | Snapshot vị thế/order được ký duyệt phải khớp lúc thực thi; không có đường flatten bỏ checker trong CRY-140. |

`Operator` có thể pause/resume theo permission hiện có nhưng không tự trở thành checker cho thay đổi risk hay Live. `Analyst Reviewer` chỉ đọc/review và không duyệt hành động tài chính trong thiết kế này. `Strategy Admin` có thể lập thay đổi settings/overlay trong quyền hiện hữu nhưng không duyệt thay đổi đó; phát hành strategy vẫn Owner-only. Các capability `approval:*:decide` là quyền duyệt riêng, không cấp quyền ghi/thực thi; checker được kiểm thêm scope, membership ACTIVE và `decided_by != requested_by`. Vai trò Owner không được miễn maker-checker.

### Phân loại risk

Server tính `INCREASE`, `REDUCTION`, `NEUTRAL` hoặc `UNKNOWN` từ cấu hình chuẩn hóa trước/sau và action policy:

- `INCREASE`: nới giới hạn/cap, tăng starting equity PAPER, exposure/leverage, thêm symbol, thay strategy/universe theo hướng tăng khả năng thực thi, tăng quyền, nâng environment, resume sau kill.
- `REDUCTION`: siết cap, giảm exposure/leverage, bỏ symbol, thu hồi quyền, pause/kill entry.
- `NEUTRAL`: thay đổi mô tả/metadata không ảnh hưởng thực thi hoặc quyền.
- `UNKNOWN`: thiếu baseline, không so sánh được version hoặc action chưa có classifier.

`INCREASE` và `UNKNOWN` cần checker. `NEUTRAL` chỉ đi fast path nếu classifier server-side chứng minh không đổi trường có hiệu lực. `REDUCTION`, pause và kill không cần chờ checker; vẫn áp dụng RBAC, CSRF, step-up theo SEC-20/action policy hiện hành và audit. Strategy release/universe DEMO/LIVE, grant quyền, release sau kill, bật environment và flatten Live vẫn cần checker theo bảng trên dù classifier trả kết quả khác.

**Không hỗ trợ `SINGLE_ADMIN_PAPER` trong CRY-140.** Nghiên cứu cũ đề xuất ngoại lệ này với cooling-off; thiết kế này loại ngoại lệ khỏi hợp đồng để giữ invariant hai membership khác nhau ở DB và tránh một chế độ tự duyệt song song. Workspace chỉ có một người đủ quyền không thể publish thay đổi tăng risk cho tới khi có checker độc lập. Thay đổi giảm risk và pause/kill vẫn hoạt động.

## 5. Hợp đồng dữ liệu và trạng thái

Mở rộng `approval_request`; giữ nguyên khóa workspace/bot/account và RLS scope hiện tại. Các trường mới tối thiểu:

- `action`: mã action allowlist ổn định do backend chọn.
- `environment`: `PAPER`, `DEMO` hoặc `LIVE` của hành động đích, lấy từ version/account đã lưu; với thao tác chuyển mode, `from`/`to` được lưu trong payload server dựng, không tin environment do body tự khai.
- `subject_version_id`, `base_version_id`, `expected_revision`: nullable với action không phải version; bắt buộc khi duyệt/publish version.
- `payload_json`: payload chuẩn hóa do server dựng, bất biến sau insert và chỉ chứa tham số cần hiển thị/thực thi; với version action, chỉ chứa ref/version cần thiết, còn diff được đọc từ version bất biến; với role change/flatten/runtime action, lưu target role hoặc snapshot tối thiểu để consume đúng mutation.
- `payload_hash`: SHA-256 32 byte của payload JSON canonical do server dựng; thêm `canonicalization_version` để khóa quy tắc serialize.
- `expires_at`, `consumed_at`, `decision_reason`; giữ `reason` làm lý do yêu cầu và các trường actor/time hiện có.
- `required_approvals` mặc định 1 và bị giới hạn đúng 1 trong phiên bản đầu; một checker khác maker là hai người tham gia.

Payload hash bao gồm action, workspace/bot/account/environment, subject/version, base version/revision, diff các trường có hiệu lực và snapshot server-side cần thiết cho hành động động. Không đưa secret/token vào payload hoặc audit. UI lấy summary/diff từ version/payload đã lưu trên server, không dùng nội dung client gửi để mô tả thứ được duyệt.

Trạng thái hợp lệ:

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> APPROVED: checker duyệt
    PENDING --> REJECTED: checker từ chối
    PENDING --> CANCELLED: maker hủy
    PENDING --> EXPIRED: quá 24 giờ
    PENDING --> STALE: resource đổi
    APPROVED --> CONSUMED: mutation nguyên tử trong 5 phút
    APPROVED --> EXPIRED: quá 5 phút
    APPROVED --> STALE: resource đổi
    REJECTED --> [*]
    CANCELLED --> [*]
    EXPIRED --> [*]
    STALE --> [*]
    CONSUMED --> [*]
```

- `PENDING` hết hạn sau 24 giờ theo đồng hồ DB. Checker phải quyết định trước hạn.
- Khi được duyệt, `expires_at` đổi thành `decided_at + 5 phút`; đây là cửa sổ tiêu thụ approval. Step-up challenge của SEC-20 vẫn TTL tối đa 5 phút và ràng buộc vào `approval_id + payload_hash`.
- Mọi quyết định yêu cầu lý do. Requester có thể hủy `PENDING`; không thể sửa/ghi đè approval đã quyết định.
- Sửa draft/resource, thay trạng thái account/runtime hoặc thu hồi capability của requester/checker làm request còn mở thành terminal `STALE`; phải tạo request mới. Nếu consume phát hiện mismatch chưa được đánh dấu trước, repository chuyển sang `STALE` và ghi audit trong transaction riêng không có mutation, commit trạng thái đó rồi service mới trả 409. Không ném lỗi làm rollback mất dấu stale. UI phân biệt stale với requester chủ động hủy (`CANCELLED`).
- Mỗi approval chỉ tiêu thụ một lần. Nếu mutation tạo side effect bất đồng bộ, cùng transaction ghi control intent/outbox với `approval_id` làm idempotency key; không gọi side effect trước khi DB commit.

## 6. Invariant DB, transaction và quyền process

- `CHECK (decided_by IS NULL OR decided_by <> requested_by)`; service còn so sánh cả user và membership. Model hiện có unique constraint `(workspace_id, user_id)` trên `user_membership`, bảo đảm trong một workspace hai membership khác nhau không thể cùng đại diện một người.
- `CHECK`/trigger giới hạn chuyển trạng thái đúng state machine gồm terminal `STALE`; `action`, scope, requester, version, revision, hash và thời điểm tạo bất biến sau insert. Không cho `DELETE`; terminal row không thể sửa ngoài metadata audit được quy định.
- FK composite workspace cho requester/checker và resource; giữ consistency `bot_id`/`trading_account_id` hiện có. RLS tách workspace; dữ liệu bot/account chỉ truy xuất trong đúng scope.
- Unique partial index ngăn hai yêu cầu đang mở cho cùng action + subject + version + payload; trước khi tạo yêu cầu mới, service đánh dấu các yêu cầu cùng resource đã hết hạn hoặc stale theo giờ DB. Quyết định và consume dùng row lock/conditional update để chỉ một transaction thắng.
- Migration phải kiểm quyền hiệu lực qua cả grant trực tiếp và role inheritance. Thu hồi `INSERT/UPDATE/DELETE` trên `approval_request` khỏi role chia sẻ `crypidian_app`; admin-web nhận `SELECT/INSERT` cùng column-level `UPDATE` chỉ cho lifecycle fields, chịu state trigger; runtime chỉ nhận `SELECT` nếu cần; process khác không sửa; không cấp `DELETE`.
- Trước consume, kiểm tra requester còn ACTIVE/còn permission để thực hiện action, checker còn ACTIVE/còn capability duyệt, caller là requester và scope/version/runtime vẫn khớp. Mọi mutation và tiêu thụ approval cùng transaction với version/control intent/audit/outbox. Nếu một operation không thể nguyên tử với DB, chỉ commit outbox đã được duyệt; consumer idempotent và không tự bỏ qua trạng thái approval.

## 7. API và UI

### API dùng chung

- `POST /api/v1/approvals`: tạo yêu cầu từ server-resolved action/resource, expected revision và lý do; trả `approval_id`, status, expiry và diff server-renderable.
- `GET /api/v1/approvals`: inbox với filter status/scope, phân trang; chỉ trả các scope người dùng được quyền xem.
- `GET /api/v1/approvals/{id}`: chi tiết action, maker, diff, reason, version/hash prefix, expiry và scope đã khử nhạy cảm.
- `POST /api/v1/approvals/{id}/decision`: approve/reject + lý do; approve yêu cầu permission theo action, membership ACTIVE khác maker và challenge SEC-20 mới.
- `POST /api/v1/approvals/{id}/cancel`: chỉ maker hủy yêu cầu còn `PENDING`.

Resource endpoint hiện có tiếp tục là điểm duy nhất tạo hiệu lực, nhưng phải nhận `approval_id` cho action bắt buộc, kiểm lại mọi invariant và tiêu thụ approval trong transaction. Không có endpoint generic “execute arbitrary approved JSON”.

### Tích hợp module

- Settings `propose/approve` trở thành adapter tới service chung; publish tăng risk chỉ chạy khi có approval còn hạn. DRAFT không bao giờ publish trực tiếp nếu cần checker.
- Risk-appetite, bot-config overlay, strategy/universe, member/BotGrant, resume/release, environment enable và flatten gọi cùng policy/repository; route cũ không được giữ đường bypass.
- UI có một mục **Phê duyệt** với tab chờ duyệt/đã quyết định, bộ lọc workspace/bot/account, diff trước–sau, lý do, người lập và hạn. Nút duyệt hiển thị chỉ khi user có quyền; backend luôn kiểm tra lại.
- Trang nguồn tạo request hiển thị trạng thái chờ checker; khi hash/revision stale, giải thích cần tạo yêu cầu mới. Pause/kill và giảm risk vẫn có thao tác nhanh, không bị giấu sau inbox.

## 8. Audit và thông báo

Ghi sự kiện append-only cho `approval.requested`, `approval.approved`, `approval.rejected`, `approval.cancelled`, `approval.expired`, `approval.consumed`, `approval.stale` và nỗ lực self-approval/permission failure. Audit gồm actor từ session, request ID, action, scope, hash, reason, trạng thái trước/sau, request/correlation ID và timestamp DB; không ghi raw secret, token hoặc payload chứa thông tin nhạy cảm.

Inbox trong Admin Web là kênh vận hành ở phạm vi CRY-140. Email/Telegram notification không thuộc ticket; hệ thống không được phụ thuộc notification để enforce approval.

## 9. Migration và tương thích

- Thêm các cột/index/constraints/triggers/RLS/grants cần thiết theo migration mới. Row `approval_request` cũ không có action/hash/version binding không được tái sử dụng: chuyển mọi row chưa terminal thành `STALE`, đặt `decision_reason='LEGACY_UNBOUND'`, giữ actor/lý do cũ và chỉ cho phép tạo request mới. Những row lịch sử terminal được giữ nguyên; không có approval cũ nào authorize mutation sau nâng cấp.
- `PUBLISHED` settings/version giữ nguyên lịch sử và `approved_by` cũ. `DRAFT` hiện có vẫn sửa được. `PROPOSED`/`APPROVED` chưa publish không có payload hash/expiry đáng tin cậy nên không được coi là approval hợp lệ: hạ về `DRAFT`, xóa metadata maker/checker inline khỏi bản nháp, giữ audit history cũ và yêu cầu lập request mới.
- Từ thời điểm migration, metadata `proposed_by`/`approved_by` trên version không còn là căn cứ authorization. Bản ghi publish mới lưu checker lấy từ `approval_request` đã consume.
- Bot overlay/risk routes direct publish bị khóa trong cùng release; không rollout schema/service theo thứ tự tạo thời gian mà DRAFT vẫn có thể publish.
- Down migration không xóa ledger đã được quyết định; production downgrade yêu cầu ứng dụng rollback và operator runbook riêng.

## 10. Tiêu chí nghiệm thu và kiểm thử

### Unit

- Risk classifier trả đúng INCREASE/REDUCTION/NEUTRAL/UNKNOWN; UNKNOWN không lọt fast path.
- Maker không tự duyệt theo cùng user hoặc membership; checker thiếu role, membership inactive hoặc khác workspace bị từ chối.
- DRAFT publish bypass bị chặn ở settings, risk-appetite và bot overlay; fast path chỉ dùng cho risk reduction/neutral được chứng minh.
- Hash/revision/base version/environment/scope hoặc quyền ACTIVE đổi sau approval → đánh dấu `STALE` bền vững rồi trả 409, không mutation.
- Pending expiry 24h; approved consume window 5m; request đã reject/cancel/expire/consume không thể dùng lại.
- Thay revision/payload chuyển approval sang terminal `STALE`; stale được phân biệt với `CANCELLED` và không thể consume.
- Hai consume đồng thời chỉ một thành công; revoke checker role trước consume làm từ chối.
- Role grant tăng quyền cần checker; revoke quyền áp dụng ngay. Pause/kill entry không chờ approval.

### PostgreSQL/Compose E2E và UI

- Migration tạo DB mới và upgrade DB hiện tại; row legacy chưa terminal thiếu `payload_json`/hash phải chuyển `STALE` và không thể authorize; CHECK/trigger chặn trực tiếp self-approval, sửa payload/hash và state transition sai.
- RLS chặn workspace/bot/account scope sai; test effective grants/inherited roles cho admin-web/runtime/process role, không chỉ role session giả.
- Owner1 lập, Owner1 tự duyệt → 403; Owner2 có quyền đúng duyệt và mutation thành công; `approved_by` lấy từ membership Owner2.
- Test full journeys cho settings DRAFT→request→approve→publish; bot overlay/risk publish; role grant; release sau kill; Live flatten preview → approve → one-time intent. Dùng fixture/fake transport; không tạo request exchange thật.
- Tamper, stale version, expired, revoked permission, duplicate/replay, cross-tenant, double-consume race và rollback lỗi đều không phát sinh mutation/side effect.
- Playwright kiểm inbox/diff/role visibility và thông báo stale/expired; client ẩn nút không thay thế API authorization.

Không commit/đánh Done cho CRY-140 trước khi unit và PostgreSQL/Compose E2E liên quan chạy đạt, không skip và không còn lỗi/flaky chưa điều tra; cập nhật/readback implementation-memory theo `AGENTS.md`.

## 11. Tài liệu tham khảo và thuật ngữ

- Đối chiếu mã hiện tại và plan ngày 26/11/2026: `settings_service.py`, `settings_router.py`, `workspace_settings.py`, `ApprovalRequest`, `auth/policy.py`, `auth/action_challenge.py`, `bot_policy.py`, risk-appetite, member/BotGrant, cùng `docs/research/security-admin-bot-2026.md` §4.2 và SECT-20…24.
- [OWASP Transaction Authorization Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Transaction_Authorization_Cheat_Sheet.html), kiểm ngày 26/11/2026: xác nhận dữ liệu cần duyệt phải có thể xem, được tạo/kiểm phía server, bảo vệ khỏi sửa và có chốt cuối ngay tại lúc thực thi.
- [OWASP Authorization Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Cheat_Sheet.html), kiểm ngày 26/11/2026: permission phải kiểm ở server trên mọi request, mặc định deny và không dựa vào UI.
- [NIST SP 800-53 Rev. 5](https://csrc.nist.gov/pubs/sp/800/53/r5/upd1/final) và [thông báo Release 5.2.0](https://csrc.nist.gov/news/2025/nist-releases-revision-to-sp-800-53-controls), kiểm ngày 26/11/2026: AC-5 (separation of duties) và AC-6 (least privilege); NIST phát hành bản 5.2.0 ngày 27/08/2025. Thiết kế dùng các kiểm soát này làm căn cứ phân quyền, không coi tài liệu NIST là cấu hình pháp lý áp thẳng cho doanh nghiệp.
- Không phát sinh thuật ngữ trading/AI mới cần bổ sung glossary; “maker-checker”, “separation of duties” và “least privilege” đã có định nghĩa trong `docs/research/glossary-vi.md`.

## 12. Các quyết định thiết kế cần người dùng duyệt

1. Dùng `approval_request` làm ledger duy nhất, mọi publish/operation bắt buộc đi qua service chung; không duy trì approval song song theo từng module.
2. Không hỗ trợ tự duyệt `SINGLE_ADMIN_PAPER` trong CRY-140; chấp nhận khóa publish tăng risk ở workspace thiếu checker, trong khi vẫn cho phép risk reduction và pause/kill.
3. Áp dụng role matrix, thời hạn request 24 giờ và consume window 5 phút như các mục trên; Live activation và high-role grant cần checker Owner khác.

Sau khi tài liệu được duyệt, bước tiếp theo mới là viết implementation plan cho CRY-140; chưa có code/schema/UI nào được thay trong vòng thiết kế này.
