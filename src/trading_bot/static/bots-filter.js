(() => {
  const bar = document.querySelector("[data-bot-status-filter]");
  if (!bar) return;
  const chips = Array.from(bar.querySelectorAll("[data-bot-filter]"));
  const rows = Array.from(document.querySelectorAll(".bot-table--list tbody tr[data-bot-status]"));
  const enabledStatuses = new Set(["ENABLED", "ACTIVE", "RUNNING"]);
  const applyFilter = (target) => {
    for (const btn of chips) {
      const active = (btn.dataset.botFilter || "all") === target;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-pressed", active ? "true" : "false");
    }
    for (const row of rows) {
      const status = row.dataset.botStatus || "";
      const readiness = row.dataset.botReadiness || "";
      const entryAllowed = row.dataset.botEntryAllowed === "true";
      let show = true;
      if (target === "ENABLED") show = enabledStatuses.has(status);
      else if (target === "READY") show = readiness === "READY";
      else if (target === "ENTRY_ALLOWED") show = entryAllowed;
      row.hidden = !show;
    }
  };
  for (const chip of chips) {
    chip.addEventListener("click", () => {
      const clicked = chip.dataset.botFilter || "all";
      const isAlreadyActive = chip.classList.contains("is-active") && clicked !== "all";
      applyFilter(isAlreadyActive ? "all" : clicked);
    });
  }
})();
