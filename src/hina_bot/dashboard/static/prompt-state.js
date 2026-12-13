(() => {
  const rows = () => Array.from(document.querySelectorAll("[data-prompt-row]"));
  const find = (root, attr, value) => Array.from(root.querySelectorAll("[" + attr + "]"))
    .find((node) => node.getAttribute(attr) === value);
  const search = document.querySelector("[data-prompt-search]");
  const kind = document.querySelector("[data-prompt-kind]");
  const enabled = document.querySelector("[data-prompt-enabled]");
  const count = document.querySelector("[data-prompt-count]");
  const globalNotice = document.querySelector("[data-prompt-notice]");
  const pending = new Map();
  let refreshTail = Promise.resolve();

  const filter = () => {
    const terms = (search?.value || "").trim().toLowerCase().split(/\s+/).filter(Boolean);
    let visible = 0;
    for (const row of rows()) {
      const haystack = (row.querySelector("summary").textContent + " " +
        row.querySelector(".prompt-read").textContent).toLowerCase();
      const matches = terms.every((term) => haystack.includes(term)) &&
        (!kind?.value || row.dataset.kind === kind.value) &&
        (!enabled?.value || row.dataset.enabled === enabled.value);
      row.hidden = !matches && !pending.has(row.dataset.promptRow);
      if (!row.hidden) visible++;
    }
    for (const list of document.querySelectorAll("[data-prompt-list]")) {
      const empty = find(document, "data-prompt-empty", list.dataset.promptList);
      if (empty) empty.hidden = Boolean(list.querySelector("[data-prompt-row]:not([hidden])"));
    }
    if (count) count.textContent = visible + " / " + rows().length + " items";
  };
  for (const input of [search, kind, enabled]) input?.addEventListener("input", filter);
  filter();

  const status = (node, message, error = false, retry = null) => {
    if (!node) return;
    node.hidden = !message;
    node.textContent = message;
    node.classList.toggle("field-error", error);
    if (retry) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "secondary";
      button.textContent = "Check again";
      button.addEventListener("click", retry, { once: true });
      node.append(" ", button);
    }
  };

  const request = async (url, options = {}) => {
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), 8000);
    try {
      return await fetch(url, { ...options, cache: "no-store", signal: controller.signal });
    } finally {
      window.clearTimeout(timer);
    }
  };
  const delay = (ms) => new Promise((resolve) => window.setTimeout(resolve, ms));
  const newNonce = (form) => {
    const nonce = form.elements.namedItem("_request_id");
    if (nonce) nonce.value = Array.from(crypto.getRandomValues(new Uint8Array(16)),
      (n) => n.toString(16).padStart(2, "0")).join("");
  };

  const refresh = (job, success) => {
    const work = refreshTail.catch(() => {}).then(async () => {
      const response = await request("/admin/prompts", { headers: { Accept: "text/html" } });
      if (!response.ok) throw new Error("Refresh failed (" + response.status + ")");
      const page = new DOMParser().parseFromString(await response.text(), "text/html");
      const audit = document.querySelector("[data-prompt-audit]");
      const nextAudit = page.querySelector("[data-prompt-audit]");
      const nextRow = find(page, "data-prompt-row", job.target);
      const oldRow = find(document, "data-prompt-row", job.target);
      const list = find(document, "data-prompt-list", job.section);
      const budgets = Array.from(document.querySelectorAll("[data-prompt-budget]")).map(
        (old) => [old, find(page, "data-prompt-budget", old.dataset.promptBudget)]
      );
      if (!audit || !nextAudit || !list || budgets.some((pair) => !pair[1])) {
        throw new Error("Incomplete prompt snapshot");
      }
      if (success && job.action !== "remove" && !nextRow) {
        throw new Error("Updated item is absent from snapshot");
      }
      if (success && job.action === "remove" && nextRow) {
        throw new Error("Removed item still exists; verify current state");
      }
      const x = window.scrollX, y = window.scrollY;
      if (success) {
        if (job.action === "remove") oldRow?.remove();
        else if (oldRow) {
          nextRow.open = oldRow.open;
          // State changes do not save text edits; retain a draft on that row too.
          if (["enable", "disable"].includes(job.action)) {
            const edit = nextRow.querySelector(".prompt-edit");
            edit.open = oldRow.querySelector(".prompt-edit").open;
            const nextForm = nextRow.querySelector("form");
            for (const input of job.form.querySelectorAll("textarea, input[type=text], select")) {
              const replacement = nextForm.elements.namedItem(input.name);
              if (replacement && input.value !== (input.tagName === "SELECT"
                ? Array.from(input.options).find((option) => option.defaultSelected)?.value
                : input.defaultValue)) replacement.value = input.value;
            }
          }
          oldRow.replaceWith(nextRow);
        } else {
          list.append(nextRow);
        }
        if (job.action === "add") {
          job.form.reset();
          job.wrapper.open = false;
        }
      }
      for (const [old, next] of budgets) old.replaceWith(next);
      for (const item of audit.querySelectorAll("details[open][id]")) {
        const next = page.getElementById(item.id);
        if (next instanceof HTMLDetailsElement) next.open = true;
      }
      audit.replaceWith(nextAudit);
      filter();
      window.scrollTo(x, y);
    });
    refreshTail = work;
    return work;
  };

  const finish = (job, message, error = false, field = null) => {
    pending.delete(job.key);
    job.form.inert = false;
    job.form.removeAttribute("aria-busy");
    newNonce(job.form);
    const current = find(document, "data-prompt-row", job.target);
    const node = error || job.action === "add" ? job.wrapper.querySelector("[data-prompt-status]")
      : current?.querySelector("[data-prompt-status]");
    status(node, message, error);
    status(globalNotice, message, error);
    filter();
    if (field) {
      const input = job.form.elements.namedItem(field);
      if (input instanceof HTMLElement) {
        input.setAttribute("aria-invalid", "true");
        input.focus();
      }
    }
  };

  const run = async (job) => {
    if (job.running) return;
    job.running = true;
    const node = job.wrapper.querySelector("[data-prompt-status]");
    try {
      if (!job.id) {
        status(node, "Submitting…");
        const response = await request(job.url, {
          method: "POST", headers: { Accept: "application/json" }, body: job.body,
        });
        if (response.status >= 400 && response.status < 500) {
          const result = await response.json().catch(() => ({}));
          const detail = result.detail;
          finish(job, detail?.message || String(detail || "Request rejected (" + response.status + ")"),
            true, detail?.field);
          return;
        }
        if (!response.ok) throw new Error("Submission failed (" + response.status + ")");
        const result = await response.json();
        if (!Number.isSafeInteger(result.command_id) || result.command_id <= 0) throw new Error("Invalid command ID");
        job.id = result.command_id;
      }
      status(node, "Applying #" + job.id + "…");
      const deadline = Date.now() + 20000;
      while (!job.result && Date.now() < deadline) {
        try {
          const response = await request("/admin/commands/" + encodeURIComponent(job.id),
            { headers: { Accept: "application/json" } });
          if (response.ok) {
            const result = await response.json();
            if (["succeeded", "failed"].includes(result.status)) job.result = result;
          }
        } catch (_) { /* Retry transient reads. */ }
        if (!job.result) await delay(350);
      }
      if (!job.result) throw new Error("Command status is not yet available");
      const success = job.result.status === "succeeded";
      await refresh(job, success);
      finish(job, success ? "Applied #" + job.id : "Failed #" + job.id + ": " +
        (job.result.error_message || job.result.error_type || "Unknown error"), !success);
    } catch (error) {
      status(node, (error.message || "Request interrupted") + ". Check again to reconcile the result.",
        true, () => void run(job));
    } finally {
      job.running = false;
    }
  };

  document.addEventListener("input", (event) => {
    if (event.target instanceof HTMLElement) event.target.removeAttribute("aria-invalid");
  });
  document.addEventListener("click", async (event) => {
    const button = event.target.closest?.("button");
    if (!button) return;
    if (button.hasAttribute("data-prompt-cancel")) {
      const form = button.closest("form");
      if (!form || form.inert) return;
      form.reset();
      form.querySelectorAll("[aria-invalid]").forEach((el) => el.removeAttribute("aria-invalid"));
      const edit = form.closest(".prompt-edit");
      if (edit) edit.open = false;
    }
    if (button.hasAttribute("data-prompt-copy")) {
      const content = button.closest("[data-prompt-row]")?.querySelector("[data-prompt-content]");
      if (!content) return;
      try {
        await navigator.clipboard.writeText(content.textContent);
        button.textContent = "Copied";
      } catch (_) {
        const range = document.createRange();
        range.selectNodeContents(content);
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
        button.textContent = "Selected — copy manually";
      }
    }
  });

  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    const wrapper = form.closest("[data-prompt-row], [data-prompt-add]");
    if (!wrapper) return;
    const submitter = event.submitter;
    const body = new URLSearchParams(new FormData(form));
    if (submitter?.name) body.set(submitter.name, submitter.value);
    const action = body.get("action");
    if (!action) { event.preventDefault(); return; }
    if (action === "remove") {
      if (!window.confirm("정말 삭제할까요?\n\n" + submitter.dataset.confirmRemove)) {
        event.preventDefault(); return;
      }
      body.set("confirm", "yes");
    }
    if (!window.fetch || !window.DOMParser || !window.crypto?.getRandomValues) {
      if (action === "remove") {
        const confirmation = document.createElement("input");
        confirmation.type = "hidden"; confirmation.name = "confirm"; confirmation.value = "yes";
        form.appendChild(confirmation);
      }
      return;
    }
    event.preventDefault();
    const url = new URL(form.getAttribute("action"), window.location.href).href;
    const section = new URL(url).pathname.endsWith("/instruction") ? "instruction" : "knowledge";
    const target = (section === "instruction" ? "instruction" : body.get("kind")) +
      ":" + (body.get("id") || "").trim().toLowerCase();
    const key = wrapper.dataset.promptRow || "add:" + section;
    if (pending.has(key) || Array.from(pending.values()).some((job) => job.target === target)) return;
    const job = { key, section, target, action, form, wrapper, body, url, id: null, result: null, running: false };
    pending.set(key, job);
    form.inert = true;
    form.setAttribute("aria-busy", "true");
    void run(job);
  });

  const notice = document.querySelector("[data-admin-command-watch]");
  if (!(notice instanceof HTMLElement)) return;

  const commandId = notice.dataset.adminCommandWatch;
  if (!commandId) return;

  const clearQueuedParamAndReload = () => {
    const url = new URL(window.location.href);
    url.searchParams.delete("queued");
    window.location.replace(url.toString());
  };

  const failNotice = (message) => {
    notice.classList.add("warning");
    notice.textContent = message;
  };

  const poll = async () => {
    const deadline = Date.now() + 20_000;

    while (Date.now() < deadline) {
      try {
        const response = await fetch(
          `/admin/commands/${encodeURIComponent(commandId)}`,
          {
            headers: { Accept: "application/json" },
            cache: "no-store",
          },
        );
        if (response.ok) {
          const command = await response.json();
          if (command.status === "succeeded") {
            clearQueuedParamAndReload();
            return;
          }
          if (command.status === "failed") {
            const detail =
              command.error_message ||
              command.error_type ||
              "알 수 없는 오류";
            failNotice(`Admin command #${commandId} 적용에 실패했습니다: ${detail}`);
            return;
          }
        }
      } catch (_) {
        // A transient dashboard read failure should not turn a successful write into
        // a visible error. Retry until the short watch window expires.
      }

      await new Promise((resolve) => window.setTimeout(resolve, 250));
    }

    notice.textContent =
      `Admin command #${commandId}가 아직 처리 중입니다. 잠시 후 새로고침하면 상태를 확인할 수 있습니다.`;
  };

  void poll();
})();
