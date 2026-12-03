(() => {
  const copyButtons = document.querySelectorAll("[data-copy-target]");
  for (const button of copyButtons) {
    button.addEventListener("click", async () => {
      const targetId = button.getAttribute("data-copy-target");
      if (!targetId) return;
      const target = document.getElementById(targetId);
      if (!target) return;
      const text = (target.dataset.copyValue || target.textContent || "").trim();
      if (!text) return;
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(text);
        }
        const original = button.textContent;
        button.textContent = "Đã sao chép";
        window.setTimeout(() => {
          button.textContent = original;
        }, 2000);
      } catch {
        // Trình duyệt không cấp quyền clipboard: giữ nguyên văn bản để người dùng tự sao chép.
      }
    });
  }

  const downloadButton = document.querySelector("[data-download-recovery]");
  if (downloadButton) {
    downloadButton.addEventListener("click", () => {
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
  }
})();
