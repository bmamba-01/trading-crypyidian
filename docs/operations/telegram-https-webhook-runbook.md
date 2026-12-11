# Runbook Triển Khai Telegram Webhook HTTPS (WP-04D / CRY-275)

## 1. Điều kiện tiên quyết trước khi đưa ra môi trường ngoài local

1. **Thu hồi & cấp lại Bot Token trên `@BotFather` (`/revoke`):**
   - Bắt buộc cấp lại token mới trước khi ra khỏi máy local nếu token cũ từng xuất hiện trong log hoặc lịch sử chat.
   - Lưu token mới vào tệp bí mật ngoài repo (quyền `0600`) trỏ bởi `TRADING_BOT_TELEGRAM_BOT_TOKEN_FILE`.
2. **Sinh `telegram_webhook_secret` ngẫu nhiên (`>= 32` ký tự `[A-Za-z0-9_-]`):**
   ```bash
   python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
   ```
   Lưu vào `TRADING_BOT_TELEGRAM_WEBHOOK_SECRET_FILE` (quyền `0600`, gitignored).
3. **Tắt relay `getUpdates` local:**
   - Không chạy `scripts/telegram_local_relay.py` trên môi trường Staging/Production; Telegram đẩy trực tiếp qua HTTPS `POST /api/v1/telegram/webhook`.

---

## 2. Reverse Proxy TLS & Allowlist Dải IP Telegram

- Đảm bảo `deploy/Caddyfile` hoặc `deploy/nginx/crypidian.conf` đã bật TLS hợp lệ và giới hạn đường dẫn `/api/v1/telegram/webhook*`:
  - Kích thước body tối đa `64KB`.
  - Allowlist đúng 2 dải IP chính thức của Telegram Bot API:
    - `149.154.160.0/20`
    - `91.108.4.0/22`
- Bật defense-in-depth ở tầng ứng dụng trong `.env`:
  ```env
  TRADING_BOT_TELEGRAM_WEBHOOK_ENFORCE_IP_ALLOWLIST=true
  ```

---

## 3. Đăng ký `setWebhook` qua HTTPS

Sử dụng helper `register_telegram_webhook(...)` trong `src/trading_bot/telegram/webhook_registration.py`:
- Bắt buộc `webhook_url` dùng `https://` công khai, không có query string, trỏ đúng `/api/v1/telegram/webhook`.
- Truyền `secret_token` vào `setWebhook` để Telegram gửi kèm header `X-Telegram-Bot-Api-Secret-Token`.
- Không ghi `bot_token` hoặc `secret_token` ra stdout/log.

---

## 4. Kiểm chứng sau triển khai

1. **Header `X-Telegram-Bot-Api-Secret-Token` sai hoặc thiếu:** phải trả về `401 unauthorized`.
2. **IP ngoài dải `149.154.160.0/20` và `91.108.4.0/22`:** bị proxy chặn hoặc tầng app trả `403 forbidden_ip`.
3. **Kiểm tra `getWebhookInfo`:** xác nhận `url` khớp HTTPS công khai và `last_error_message` trống.
