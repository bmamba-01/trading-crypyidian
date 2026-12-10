# Ma trận sẵn sàng Paper-to-Live & Bao phủ Maker-Checker (`CRY-460` / `SEC-21`)

> **Trạng thái môi trường:** Mặc định `PAPER`, khóa `LIVE`. Không có route/connector giao dịch Live tự động được mở trong tài liệu này.
> **Liên kết:** [implementation-memory.md](./implementation-memory.md) · [project-status.md](./project-status.md)

## 1. Nguyên tắc kiểm soát rủi ro

- Mọi thay đổi **tăng rủi ro** (`RiskClassification.INCREASE`), **không chứng minh được mức độ rủi ro** (`RiskClassification.UNKNOWN`), hoặc hành động nhạy cảm cố định (`always_require_checker=True`) đều bắt buộc qua `ApprovalService` (`approval_request` trên PostgreSQL) với **2 membership độc lập** (`requested_by <> decided_by` và `requested_by_user_id <> decided_by_user_id`).
- Mọi quyết định duyệt (`APPROVE`) đều yêu cầu **SEC-20 Step-Up** (challenge một lần gắn `approval_id` + `decision` + `payload_hash`, TTL ≤ 5 phút) và kiểm tra lại trạng thái `ACTIVE` + quyền hiệu lực của checker ngay tại thời điểm `consume_request`.
- Tiêu thụ approval diễn ra **một lần duy nhất (`FOR UPDATE`) trong cùng transaction DB** với mutation/outbox; sai `payload_hash` hoặc `expected_revision` sẽ ghi bền vững `STALE` trước khi trả `409`.
- **Fast path không qua approval:** `pause_bot`, `kill_workspace`, thu hồi `BotGrant` (`revoke`), siết giới hạn rủi ro / giảm role (`REDUCTION` / `NEUTRAL`) phải xử lý tức thời kể cả khi không có checker.

## 2. Ma trận hành động ảnh hưởng Live (Route → Quyền → Scope → Step-up → Approval → Audit)

| Nhóm hành động | Route / Service hiện hữu | Writer Permission | Checker Roles (`ApprovalPolicy`) | Scope | Step-up Action (`SEC-20`) | Approval Action (`SEC-21`) | Audit Event | Trạng thái |
|---|---|---|---|---|---|---|---|---|
| **Nới exposure / leverage / loss cap** | `POST /api/v1/settings/drafts/{id}/publish` (`SettingsAdminService.publish_draft`) | `settings:write` | Owner, Strategy Admin | Workspace | `settings.publish` | `settings.publish` | `approval.*`, `settings.published` | **Đã khóa & E2E** |
| **Rollback settings làm tăng risk** | `POST /api/v1/settings/versions/{v}/rollback` (`SettingsAdminService.rollback`) | `settings:write` | Owner, Strategy Admin | Workspace | `settings.rollback` | `settings.rollback` | `approval.*`, `settings.rolled_back` | **Đã khóa & E2E** |
| **Lưu Risk Appetite tăng risk** | `RiskAppetiteService.save` / `risk_appetite_page_router.py` | `risk_profile:write` | Owner, Risk Admin | Workspace | `risk_appetite.save` | `risk_appetite.save` | `approval.*`, `risk_profile.*` | **Đã khóa & E2E** |
| **Publish / Rollback cấu hình bot** | `POST /api/v1/bots/{id}/config-drafts/{d}/publish`, `.../rollback` | `strategy:write` | Owner, Strategy Admin | Bot + Account | `bot.config.publish` / `rollback` | `bot.config.publish` / `rollback` | `approval.*`, `bot.config.*` | **Đã khóa & E2E** |
| **Publish / Retire Strategy Release** | `StrategyReleaseAdminService.publish` / `retire` | `risk_profile:write` | Owner, Risk Admin | Workspace | `strategy_release.*` | `strategy_release.*` | `approval.*`, `strategy_release.*` | **Đã khóa & E2E** |
| **Thêm symbol / Watchlist (`DEMO`/`LIVE`)** | `POST /api/v1/watchlists` (`watchlist_router.py`) | `watchlist:write` | Owner, Strategy Admin | Workspace + Env | `watchlist.write` | `watchlist.write` | `approval.*`, `watchlist.*` | **Đã khóa** |
| **Tăng quyền role / đổi Owner** | `PATCH /api/v1/members/{id}/role` (`members_router.py`) | `member:write` | **Owner-only** | Workspace | `member.role.write` | `member.role.write` | `approval.*`, `member.role_updated` | **Đã khóa & E2E** |
| **Mời thành viên mới** | `POST /api/v1/members/invitations` (`members_router.py`) | `member:write` | **Owner-only** | Workspace | `member.invitation.create` | `member.invitation.create` | `approval.*`, `member.invitation_created` | **Đã khóa (`CRY-460`)** |
| **Reset MFA quản trị** | `POST /api/v1/members/recovery/mfa-reset` (`members_router.py`) | `member:write` | **Owner-only** | Workspace + Member | `member.mfa.reset` | `member.mfa.reset` | `approval.*`, `member.mfa_recovery_reset` | **Đã khóa (`CRY-460`)** |
| **Cấp mới / mở rộng `BotGrant`** | `POST /api/v1/bot-grants` (`BotGrantAdminService.grant`) | `member:write` | **Owner-only** | Bot + Account | `bot_grant.write` | `bot_grant.write` | `approval.*`, `bot.grant.*` | **Đã khóa & E2E** |
| **Resume bot / Enable bot sau sự cố** | `POST /api/v1/bots/{id}/runtime/resume`, `.../enable` | `runtime:resume` | Owner, Risk Admin, Operator (`RUNTIME_RESUME`) | Bot | `bot.runtime.resume` / `bot.enable` | `bot.runtime.resume` / `bot.enable` | `approval.*`, `bot.runtime.resumed` / `bot.enabled` | **Đã khóa & E2E** |
| **Release workspace sau Kill Switch** | `POST /api/v1/workspace/runtime/release` | `workspace:kill` | Owner, Risk Admin | Workspace | `workspace.runtime.release` | `workspace.runtime.release` | `approval.*`, `workspace.runtime.released` | **Đã khóa & E2E** |
| **Flatten workspace có kiểm soát** | `POST /api/v1/workspace/flatten/confirm` & `/admin/flatten/confirm` | `workspace:kill` | Owner, Risk Admin | Workspace | `workspace.flatten.confirm` | `workspace.flatten.confirm` | `approval.*`, `flatten.*` | **Đã khóa & E2E** |
| **Bật môi trường Demo (`DEMO`)** | Contract policy (chưa mở route binding) | `workspace:kill` | Owner, Risk Admin | Workspace + Env | `environment.demo.enable` | `environment.demo.enable` | `approval.*` | **Contract khóa sẵn** |
| **Bật môi trường Live (`LIVE`)** | Contract policy (chưa mở route binding) | `member:write` | **Owner-only** | Workspace + Env | `environment.live.enable` | `environment.live.enable` | `approval.*` | **Contract khóa sẵn** |
| **Bind account / key reference sản xuất** | Contract policy (chưa mở route binding) | `secret:write` | **Owner-only** | Workspace + Account | `account.credential.bind` | `account.credential.bind` | `approval.*` | **Contract khóa sẵn (`CRY-460`)** |

## 3. Hành động giảm rủi ro / khẩn cấp (Fast Path — không qua approval)

- `POST /api/v1/bots/{id}/runtime/pause` (`BotRuntimeControlService.pause_bot`): áp dụng tức thời.
- `POST /api/v1/workspace/runtime/kill` (`BotRuntimeControlService.pause_workspace`): áp dụng tức thời.
- `POST /api/v1/bot-grants/revoke` (`BotGrantAdminService.revoke`): thu hồi quyền tức thời.
- `PATCH /api/v1/members/{id}/role` giảm hoặc giữ nguyên tập quyền: áp dụng tức thời.
- `SettingsAdminService` / `BotConfigAdminService` khi `RiskClassification` là `REDUCTION` hoặc `NEUTRAL`: áp dụng tức thời sau bước kiểm tra hợp lệ.


## CRY-462 — Secret và egress còn chờ Owner

- Contract fail-closed trong code chỉ là một phần; chưa có provider production adapter và chưa chọn Vault/KMS/nhà cung cấp.
- Profile production khóa Live và yêu cầu Owner provision external networks. Quyền kết nối Binance phải được firewall allowlist theo IP/host; chỉ nhìn thấy `exchange_egress_prod` trong Compose không chứng minh firewall đã chặn đường khác.
- G1 chỉ đạt sau khi Owner cung cấp nền tảng/provider, key Futures tối thiểu quyền, xác nhận withdrawal/internal/universal transfer bị tắt, IP egress cố định, cùng bằng chứng policy mạng.
