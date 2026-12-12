# Mẫu Hồ sơ Readiness G0–G5 & Release Gate (OPS07F / Task 10)

**Schema Version:** `ops07f-dossier-v1`
**Nguyên tắc:** Mọi quyết định mở Live đều phải đi qua server-side gate (`evaluate_live_readiness_gate`). Tài liệu/UI không thể tự mở dispatch. Ngay cả khi G0–G5 đều đạt, **Live vẫn giữ khóa (`live_dispatch_allowed = false`)** cho tới khi có hồ sơ và chữ ký **G6 (Canary Live)** tách biệt.

---

## 1. Thông tin định danh & Scope bất biến (gắn vào `dossier_hash`)

| Trường | Giá trị (Owner/Release cung cấp — không tự bịa) |
| --- | --- |
| `schema_version` | `ops07f-dossier-v1` |
| `build_hash` | `<git-commit-sha + image-@sha256:...>` |
| `config_hash` | `<sha256-published-server-config>` |
| `risk_profile_hash` | `<sha256-SignedLiveRiskProfile-CRY-464>` |
| `venue` / `environment` | `binance_usdm` / `LIVE` |
| `account_id` | Đã được Owner chỉ định ngoài Git (nạp qua cấu hình runtime/secret, không lưu email/PII cá nhân trong Git) |
| `symbols` / `strategy_release_ids` | Top 100 Binance USDⓈ-M Perpetual theo `quoteVolume` 24h giảm dần (`select_top_volume_usdm_symbols(..., limit=100)`) + `strategy_release_id` đang pin |
| `max_leverage` | **`10x`** (đã chốt ngày 12/12/2026) |
| `required_demo_days` / `required_demo_samples` | **`14` ngày / `30` mẫu tối thiểu** (khung `30–50`, đã chốt ngày 12/12/2026) |
| `created_at` / `expires_at` | `<UTC ISO-8601>` |

---

## 2. Trạng thái bằng chứng theo từng cổng độc lập (G0–G5)

> Không coi trạng thái ticket "Done" là bằng chứng thay cho kết quả test/evidence thực tế có `evidence_hash` và thời hạn `expires_at`.

| Cổng | Phạm vi kiểm chứng | Ticket liên quan | Trạng thái hiện tại (25/11/2026) | Chủ thể xử lý (Actionable Owner) |
| --- | --- | --- | --- | --- |
| **G0** | Điều kiện tài khoản Owner + Ma trận quyền & maker-checker | `CRY-459`, `CRY-460` | **BLOCKED / OPEN** (chờ xác nhận tài khoản & maker-checker coverage) | Owner |
| **G1** | Tách mode Live + Ranh giới secret/key/egress gateway-only | `CRY-461`, `CRY-462`, `CRY-148` | **BLOCKED / OPEN** (chờ WP-03 Demo boundary + secret manager thật) | Security / Platform Owner |
| **G2** | Preflight chỉ đọc & đối soát trạng thái sàn | `CRY-463` | **CODE & E2E VERIFIED** (16 passed/18.75s, commit `75ca5dee`) | Execution / Ops Engineer |
| **G3** | Semantics equity, cửa sổ lỗ & hard limits có chữ ký | `CRY-464` | **ĐÃ CHỐT VỐN `1000 USDT`, MAX LEVERAGE `10x`, TOP-100 VOLUME & `account_id` NGOÀI GIT** | Risk Owner |
| **G4** | Production Compose overlay, Backup/Restore RPO/RTO & Demo prospective window/sample | `CRY-465`, `CRY-106`, `CRY-17` | **ĐÃ CHỐT DOCKER COMPOSE, DOCKER SECRETS, RPO ≤ 15p / RTO ≤ 30p, DEMO 14 NGÀY / ≥30 MẪU** | Platform & Risk Owner |
| **G5** | Ma trận E2E fail-closed, Security review & Runbook/On-Call/Drill | `CRY-466`, `CRY-467`, `CRY-271` | **ĐÃ CHỐT TELEGRAM BOT + OWNER PRIMARY + AUTO-PAUSE 15p + DRILL ĐẠT** | Ops & Security Reviewer |

---

## 3. Chữ ký phê duyệt độc lập (Tách `CODE_RELEASE` và `RISK_CAPITAL`)

- **Phê duyệt phát hành mã nguồn (`CODE_RELEASE`):**
  - `actor_id` / `membership_id` / `role`: `[Owner sử dụng membership CODE_RELEASE, ví dụ owner-primary]`
  - `approved_dossier_hash`: `<khớp chính xác dossier.compute_dossier_hash()>`
- **Phê duyệt rủi ro & vốn (`RISK_CAPITAL`):**
  - `actor_id` / `membership_id` / `role`: `[Owner sử dụng membership RISK_CAPITAL tách biệt, ví dụ risk-approver — bắt buộc khác membership CODE_RELEASE để thỏa kiểm tra SELF_APPROVAL_FORBIDDEN của server gate]`
  - `approved_dossier_hash`: `<khớp chính xác dossier.compute_dossier_hash()>`
- **Cấm tuyệt đối:**
  - Tự duyệt (`actor_id == executor_actor_id` hoặc `code_approver == risk_approver`).
  - Bất kỳ `AI_AGENT` nào tạo chữ ký, nới cap hoặc chuyển trạng thái gate (`AI_APPROVAL_FORBIDDEN`).
  - Dùng role đã bị thu hồi (`role_revoked = true`).


> **Bổ sung CRY-462:** G1 phải đính kèm bằng chứng provider secret được Owner chọn, kết quả `GET /sapi/v1/account/apiRestrictions`, IP egress cố định và firewall policy của các external network. `docker compose config` chỉ kiểm tra cấu hình gắn network/secret, không chứng minh luật firewall; nếu thiếu một bằng chứng thì G1 vẫn OPEN và Live vẫn khóa.
