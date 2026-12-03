(() => {
  document.addEventListener("submit", async (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || !form.matches("[data-recovery-codes-form]")) return;

    event.preventDefault();
    const submitButton = form.querySelector('button[type="submit"]');
    const status = form.querySelector("[data-recovery-submit-status]");
    if (submitButton) submitButton.disabled = true;

    try {
      const response = await fetch(form.action, {
        method: form.method.toUpperCase(),
        body: new URLSearchParams(new FormData(form)),
        credentials: "same-origin",
        headers: { Accept: "text/html" },
      });
      const responseHtml = await response.text();
      const responseDocument = new DOMParser().parseFromString(responseHtml, "text/html");

      if (response.redirected) {
        window.location.assign(response.url);
        return;
      }

      const currentSection = document.querySelector("[data-recovery-section]");
      const responseSection = responseDocument.querySelector("[data-recovery-section]");
      if (!currentSection || !responseSection) {
        if (status) status.textContent = "Không thể xác nhận kết quả. Hãy tải lại trạng thái trước khi thử lại.";
        return;
      }

      currentSection.replaceWith(responseSection);
      const output = responseSection.querySelector("[data-recovery-output]");
      const alert = responseSection.querySelector('[role="alert"]');
      (output || alert)?.focus();
    } catch {
      if (status) status.textContent = "Không thể kết nối. Hãy tải lại trạng thái trước khi thử lại.";
    } finally {
      if (submitButton?.isConnected) submitButton.disabled = false;
    }
  });

  document.addEventListener("click", async (event) => {
    const eventTarget = event.target instanceof Element ? event.target : null;
    const copyButton = eventTarget?.closest("button[data-copy-target]");
    if (copyButton) {
      const targetId = copyButton.getAttribute("data-copy-target");
      if (!targetId) return;
      const target = document.getElementById(targetId);
      if (!target) return;
      const text = (target.dataset.copyValue || target.textContent || "").trim();
      if (!text) return;
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(text);
        }
        const original = copyButton.textContent;
        copyButton.textContent = "Đã sao chép";
        window.setTimeout(() => {
          copyButton.textContent = original;
        }, 2000);
      } catch {
        // Trình duyệt không cấp quyền clipboard: giữ nguyên văn bản để người dùng tự sao chép.
      }
      return;
    }

    const downloadButton = eventTarget?.closest("button[data-download-recovery]");
    if (!downloadButton) return;
    const list = document.getElementById("recovery-codes-list");
    if (!list) return;
    const text = (list.dataset.copyValue || list.textContent || "").trim();
    if (!text) return;
    const blob = new Blob([text + "\n"], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = "crypidian-recovery-codes.txt";
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    URL.revokeObjectURL(url);
  });

  window.addEventListener("pagehide", () => {
    document.querySelector("[data-recovery-output]")?.remove();
  });
})();
