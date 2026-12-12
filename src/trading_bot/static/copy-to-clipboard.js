// Sao chép tập trung để các trang không làm lộ nội dung bí mật trong thông báo.
(() => {
  "use strict";

  const notify = (options) => {
    window.crypidianToast?.show({ timeout: 2500, ...options });
  };

  const copy = async (value, options = {}) => {
    const secret = Boolean(options.secret || options.button?.hasAttribute("data-copy-secret"));
    try {
      if (!navigator.clipboard?.writeText) throw new Error("clipboard_unavailable");
      await navigator.clipboard.writeText(String(value ?? ""));
      notify({
        tone: "success",
        title: options.successTitle || "Đã sao chép",
        message: secret
          ? options.secretMessage || "Dữ liệu nhạy cảm đã được sao chép. Hãy lưu trữ an toàn."
          : options.successMessage || "Nội dung đã được lưu vào bộ nhớ tạm.",
      });
      return true;
    } catch {
      notify({
        tone: "warning",
        title: options.failureTitle || "Không sao chép được",
        message: secret
          ? options.secretFailureMessage || "Trình duyệt chặn bộ nhớ tạm; hãy chọn và sao chép thủ công."
          : options.failureMessage || "Trình duyệt chặn bộ nhớ tạm; hãy chọn và sao chép thủ công.",
      });
      return false;
    }
  };

  window.CrypidianClipboard = Object.freeze({ copy });
})();
