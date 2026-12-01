# Báo cáo nghiên cứu lịch sử chiến lược & thực nghiệm AI-5 (01/12/2026)

- **Phạm vi:** Nghiên cứu dữ liệu lịch sử thật `BINANCE_USDM_REST_BACKFILL` trên stack local `crypidian-review` (20 coin × 6–12 tháng, `2025-11-17` → `2026-11-22`), đánh giá hiệu năng `H03` đa khung (`15m`, `1h`, `4h`), thực nghiệm huấn luyện `cpu-logistic-v1` trên Holdout TEST thật (`≥ 1.000` mẫu), và xây dựng bộ 11 feature bất biến theo quy mô giá (`ai5-scale-invariant-v1`).
- **Liên kết mã nguồn:**
  - Migration vá bug gốc `provider` vs `source_id`: `migrations/versions/i2c3d4e5f6a7_ai5_fix_training_provider_scope.py`
  - Chỉ báo chuẩn hóa `atr_pct`: `src/trading_bot/domain/market/features.py`
  - Bộ 11 feature bất biến theo quy mô giá: `src/trading_bot/domain/learning/normalized_features.py`

## 1. So sánh hiệu năng lịch sử thật `H03` đa khung (hồ sơ chi phí PAPER: fee 0,05%, slippage 0,02%, spread 0,01%)

| Release | Khung | Số coin | Số lệnh (`n`) | WinRate % | Expectancy (R) | Profit Factor | Net PnL (USDT) | Total Cost (USDT) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `h03-v3-15m` *(6 tháng, DB outcomes)* | `15m` | 15 | 2.890 | 26,78% | `-0,1968 R` | `0,683` | `-41.283,78` | `41.859,14` |
| `h03-v3-1h` *(12 tháng)* | `1h` | 20 | 1.507 | 28,73% | `-0,1781 R` | `0,705` | `-23.890,24` | `21.611,67` |
| `h03-v4-1h` *(12 tháng)* | `1h` | 20 | 703 | 28,45% | `-0,1657 R` | `0,723` | `-11.233,61` | `10.149,33` |
| `h03-v3-4h` *(12 tháng)* | `4h` | 20 | 366 | 29,23% | `-0,0505 R` | `0,913` | `-1.838,98` | `3.312,92` |
| **`h03-v4-4h` *(12 tháng)*** | **`4h`** | **20** | **161** | **33,54%** | **`+0,1665 R`** | **`1,308`** | **`+2.693,22`** | **`1.286,71`** |

### Nhận định chính
1. **Chi phí giao dịch là thủ phạm số 1 ở khung thấp:** Trên `h03-v3-15m`, Gross PnL là `+575,35 USDT` (gần hòa vốn), nhưng tổng phí + trượt giá lên tới `41.859,14 USDT` (`0,192 R/lệnh`), biến toàn bộ chiến lược thành lỗ nặng (`PF = 0,683`).
2. **Nâng khung lên `4h` kết hợp bộ lọc xu hướng `v4` (`adx_14`, `efficiency_ratio_40`) đảo chiều hoàn toàn kỳ vọng:** `h03-v4-4h` giảm tổng chi phí hơn **32 lần** (xuống `1.286,71 USDT`), đưa Win Rate lên `33,54%`, Expectancy lên **`+0,1665 R`** và Profit Factor lên **`1,308`** (`+2.693,22 USDT` trên 20 coin × 12 tháng).
3. Trên nhóm 5 coin lớn (`BTCUSDT`, `ETHUSDT`, `AAVEUSDT`, `ZECUSDT`, `XMRUSDT`, 6 tháng), `h03-v4-1h` cũng đạt kỳ vọng dương nhẹ (`+0,016 R`, `+292,38 USDT`, `n = 188`), trong khi mở rộng sang 20 coin gồm nhiều altcoin nhiễu thì `h03-v4-1h` lại âm (`-0,1657 R`). Do đó **chọn lọc vũ trụ coin + khung `4h`** là đòn bẩy cải thiện lớn nhất.

## 2. Kết quả thực nghiệm CPU Trainer (`cpu-logistic-v1`) trên Holdout TEST thật (1.170 mẫu)

- Chia tập theo thời gian trên 2.890 lệnh thật `H03-v3-15m` (không rò rỉ tương lai):
  - `TRAIN` (`< 2026-08-15`): 1.273 mẫu (343 Win / 930 Loss)
  - `VALIDATION` (`2026-08-15 → 2026-09-12`): 447 mẫu (122 Win / 325 Loss)
  - `TEST Holdout` (`≥ 2026-09-12`): **1.170 mẫu** (309 Win / 861 Loss — vượt ngưỡng policy `≥ 1.000` mẫu tổng và `≥ 100` mẫu mỗi lớp cho bài toán thắng/thua).

| Mô hình (trên 1.170 mẫu Holdout TEST) | Log-loss (Baseline `0,57738`) | Brier (Baseline `0,19438`) | ECE (`≤ 0,05`) | AUC |
| --- | ---: | ---: | ---: | ---: |
| Hiện tại (1 feature `15m:atr_14` thô) | `0,57939` (`+0,00202`, thua baseline) | `0,19520` (`+0,00082`) | `0,02921` | `0,5107` |
| Thử nghiệm 5 feature chuẩn hóa (`log(atr14)`, `cost_r`, `log(exp)`, `sin/cos(hour)`) | **`0,57532`** (`-0,00206`, thắng baseline) | **`0,19366`** (`-0,00072`) | `0,03130` | **`0,5573`** |

## 3. Bộ 11 feature bất biến theo quy mô giá (`ai5-scale-invariant-v1`)

Đã chuẩn hóa trong `src/trading_bot/domain/learning/normalized_features.py` (kiểm chứng bất biến theo quy mô giá tới `1e-10` và chống lookahead trong `tests/unit/test_scale_invariant_learning_features.py`):
1. `atr_pct_14` (`atr_14 / close`)
2. `adx_14_norm` (`adx_14 / 100`)
3. `efficiency_ratio_40`
4. `rsi_14_norm` (`(rsi_14 - 50) / 50`)
5. `realized_volatility_20`
6. `ema_distance_20_pct` (`(close - ema_20) / close`)
7. `volume_ratio_20` (`log1p(vol / mean_vol_20)`)
8. `bar_return_1` (`(close - open) / open`)
9. `hour_sin` & 10. `hour_cos` (chu kỳ phiên 24h UTC)
11. `estimated_cost_r` (`(estimated_fee + estimated_slippage) / risk_amount`)

## 4. Khuyến nghị bước tiếp theo
- Chuyển trọng tâm PAPER / thử nghiệm cấu hình sang **`h03-v4-4h`** (PF `1,308`, `+0,1665 R`) và tách riêng vũ trụ coin lớn (`BTC/ETH/AAVE/ZEC/XMR`) khi chạy `h03-v4-1h`.
- Khi chạy replay `TRAINING_BASE` đợt mới (trên DB đã nâng cấp migration `i2c3d4e5f6a7`), dùng bộ `ai5-scale-invariant-v1` trên lịch sử dài hơn (24–36 tháng khung `4h` × 30–50 coin để đủ `≥ 1.000` mẫu TEST trên chính khung `4h`) rồi mới đánh giá kích hoạt `SHADOW`.
