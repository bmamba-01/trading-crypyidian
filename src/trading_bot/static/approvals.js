(() => {
  const root = document.getElementById("approval-inbox-root");
  if (!root) return;

  const csrfToken = root.dataset.csrfToken || "";
  const detailCard = document.getElementById("approval-detail-card");
  const errorBox = document.getElementById("approval-error-msg");
  const statusBox = document.getElementById("approval-status-msg");

  function showError(msg) {
    if (!errorBox) return;
    errorBox.textContent = msg;
    errorBox.hidden = false;
  }

  function clearError() {
    if (!errorBox) return;
    errorBox.textContent = "";
    errorBox.hidden = true;
  }

  async function submitDecision(decision) {
    if (!detailCard) return;
    clearError();
    const approvalId = detailCard.dataset.approvalId;
    const action = detailCard.dataset.action;
    const reasonEl = document.getElementById("decision-reason");
    const challengeEl = document.getElementById("decision-challenge-id");
    const codeEl = document.getElementById("decision-totp-code");

    const reason = (reasonEl && reasonEl.value || "").trim();
    if (!reason) {
      showError("Cần nhập lý do quyết định.");
      return;
    }

    let challengeId = (challengeEl && challengeEl.value || "").trim();
    const code = (codeEl && codeEl.value || "").trim();

    try {
      if (!challengeId && code) {
        const fullHash = detailCard.dataset.payloadHashFull || "";
        const chResp = await fetch("/api/v1/auth/challenges", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-CSRF-Token": csrfToken,
          },
          body: JSON.stringify({
            action,
            payload: {
              approval_id: approvalId,
              decision,
              payload_hash: fullHash,
            },
          }),
        });
        if (chResp.ok) {
          const chData = await chResp.json();
          challengeId = chData.challenge?.id || "";
        }
      }

      const resp = await fetch(`/api/v1/approvals/${approvalId}/decision`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": csrfToken,
        },
        body: JSON.stringify({
          decision,
          reason,
          challenge_id: challengeId || null,
          code: code || null,
        }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        const detail = data?.detail;
        showError(typeof detail === "object" ? `${detail.code}: ${detail.message}` : String(detail || "Lỗi phê duyệt"));
        return;
      }
      if (statusBox) {
        statusBox.textContent = `Đã cập nhật trạng thái: ${data.status}`;
      }
      window.location.reload();
    } catch (err) {
      showError(`Lỗi kết nối: ${err}`);
    }
  }

  async function submitCancel() {
    if (!detailCard) return;
    clearError();
    const approvalId = detailCard.dataset.approvalId;
    const reasonEl = document.getElementById("cancel-reason");
    const reason = (reasonEl && reasonEl.value || "").trim();
    if (!reason) {
      showError("Cần nhập lý do hủy yêu cầu.");
      return;
    }

    try {
      const resp = await fetch(`/api/v1/approvals/${approvalId}/cancel`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-CSRF-Token": csrfToken,
        },
        body: JSON.stringify({ reason }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        const detail = data?.detail;
        showError(typeof detail === "object" ? `${detail.code}: ${detail.message}` : String(detail || "Lỗi hủy yêu cầu"));
        return;
      }
      window.location.reload();
    } catch (err) {
      showError(`Lỗi kết nối: ${err}`);
    }
  }

  const approveBtn = document.getElementById("btn-approve-request");
  const rejectBtn = document.getElementById("btn-reject-request");
  const cancelBtn = document.getElementById("btn-cancel-request");

  if (approveBtn) approveBtn.addEventListener("click", () => submitDecision("APPROVE"));
  if (rejectBtn) rejectBtn.addEventListener("click", () => submitDecision("REJECT"));
  if (cancelBtn) cancelBtn.addEventListener("click", submitCancel);
})();
