/* Popup xác thực lại MFA toàn cục (step-up 15 phút, không làm mất trạng thái trang). */
(() => {
  const dialog = document.getElementById("global-mfa-reauth-dialog");
  if (!dialog) return;

  const form = document.getElementById("global-mfa-reauth-form");
  const passwordInput = document.getElementById("global-mfa-password");
  const codeInput = document.getElementById("global-mfa-code");
  const errorBox = document.getElementById("global-mfa-error");
  const submitBtn = document.getElementById("global-mfa-submit");

  let activeBanner = null;

  const getCsrfToken = () =>
    dialog.dataset.csrfToken ||
    document.querySelector('input[name="csrf_token"]')?.value ||
    "";

  const openDialog = (banner = null) => {
    activeBanner = banner;
    if (errorBox) {
      errorBox.hidden = true;
      errorBox.textContent = "";
    }
    if (typeof dialog.showModal === "function" && !dialog.open) {
      dialog.showModal();
    } else {
      dialog.setAttribute("open", "");
    }
    passwordInput?.focus();
  };

  const closeDialog = () => {
    if (typeof dialog.close === "function" && dialog.open) {
      dialog.close();
    } else {
      dialog.removeAttribute("open");
    }
  };

  dialog.querySelectorAll("[data-mfa-reauth-close]").forEach((btn) => {
    btn.addEventListener("click", closeDialog);
  });

  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) closeDialog();
  });

  form?.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!form.reportValidity()) return;
    const password = passwordInput?.value || "";
    const code = (codeInput?.value || "").trim();
    if (submitBtn) submitBtn.disabled = true;
    if (errorBox) errorBox.hidden = true;

    try {
      const response = await fetch("/api/v1/auth/reauthenticate", {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": getCsrfToken(),
        },
        body: JSON.stringify({ password, code }),
      });
      if (!response.ok) {
        const payload = await response.json().catch(() => ({}));
        const msg =
          typeof payload?.detail === "string"
            ? payload.detail
            : "Mật khẩu hoặc mã 2FA chưa đúng. Vui lòng kiểm tra lại.";
        throw new Error(msg);
      }

      form.reset();
      closeDialog();
      if (activeBanner) {
        activeBanner.classList.remove("alert-danger", "bot-notice--danger");
        activeBanner.classList.add("bot-notice--success");
        activeBanner.innerHTML =
          "<strong>Đã xác thực MFA thành công.</strong> Phiên xác thực 2FA có hiệu lực 15 phút — anh có thể bấm lại nút thao tác.";
      }
      window.crypidianToast?.show({
        tone: "success",
        title: "Xác thực MFA thành công",
        message: "Đã gia hạn xác thực 2FA trong 15 phút (giữ nguyên trang hiện tại).",
      });
    } catch (err) {
      if (errorBox) {
        errorBox.textContent = err instanceof Error ? err.message : "Xác thực thất bại.";
        errorBox.hidden = false;
      }
      codeInput?.focus();
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  });

  window.crypidianMfaReauth = { open: openDialog, close: closeDialog };

  // Tự động phát hiện thông báo yêu cầu MFA gần đây trên mọi trang Admin.
  const MFA_PATTERN = /Cần xác thực MFA gần đây|RECENT_MFA_REQUIRED/i;
  const alerts = Array.from(
    document.querySelectorAll('[role="alert"], .alert, .bot-notice--danger, .sc-alert')
  );
  for (const alertEl of alerts) {
    if (alertEl === errorBox) continue;
    if (!MFA_PATTERN.test(alertEl.textContent || "")) continue;
    if (!alertEl.querySelector("[data-mfa-reauth-open]")) {
      const actionWrap = document.createElement("div");
      actionWrap.className = "mfa-reauth-alert-actions";
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn btn-sm btn-primary";
      btn.setAttribute("data-mfa-reauth-open", "");
      btn.textContent = "Xác thực MFA ngay";
      btn.addEventListener("click", () => openDialog(alertEl));
      actionWrap.appendChild(btn);
      alertEl.appendChild(actionWrap);
    }
    openDialog(alertEl);
    break;
  }
})();
