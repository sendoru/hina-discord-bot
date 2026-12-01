(() => {
  const boundEditors = new WeakSet();
  const resetAllForm = document.querySelector("[data-runtime-reset-all-form]");
  resetAllForm?.addEventListener("submit", (event) => {
    const hasDrafts = document.querySelector(
      '[data-runtime-config-editor].is-editing, [data-runtime-collection-manage][aria-expanded="true"], .runtime-provider-editor[open]',
    );
    const warning = "Clear all runtime DB overrides? This restores startup settings." +
      (hasDrafts ? " Open setting drafts will be discarded." : "");
    if (!window.confirm(warning)) {
      event.preventDefault();
      return;
    }
    resetAllForm.elements.namedItem("confirm").value = "yes";
  });

  document.addEventListener("reset", (event) => {
    const form = event.target;
    if (form.id !== "runtime-provider-route-form") return;
    const editor = form.closest(".runtime-provider-editor");
    editor.open = false;
    editor.querySelector("summary").focus();
  });

  const searchInput = document.querySelector("[data-runtime-config-search-input]");
  const searchCount = document.querySelector("[data-runtime-config-search-count]");
  const noResults = document.querySelector("[data-runtime-config-no-results]");
  const sections = Array.from(document.querySelectorAll("[data-runtime-config-section]"));
  let openBeforeSearch = null;
  const sectionStorageKey = "hina.runtime-config.sections";
  try {
    const saved = JSON.parse(sessionStorage.getItem(sectionStorageKey) || "null");
    if (saved && typeof saved === "object") {
      for (const section of sections) {
        if (typeof saved[section.id] === "boolean") section.open = saved[section.id];
      }
    }
  } catch (_) { /* Storage may be disabled. */ }
  for (const section of sections) {
    section.addEventListener("toggle", () => {
      if (searchInput?.value.trim()) return;
      try {
        sessionStorage.setItem(sectionStorageKey, JSON.stringify(
          Object.fromEntries(sections.map((item) => [item.id, item.open])),
        ));
      } catch (_) { /* Storage may be disabled. */ }
    });
  }

  const filterSettings = () => {
    if (!(searchInput instanceof HTMLInputElement)) return;
    const query = searchInput.value.trim().toLocaleLowerCase();
    if (query && openBeforeSearch === null) {
      openBeforeSearch = new Map(sections.map((section) => [section, section.open]));
    }

    let matched = 0;
    let total = 0;
    for (const section of sections) {
      const settingRows = section.querySelectorAll("[data-runtime-config-setting-row]");
      let visible = 0;
      for (const settingRow of settingRows) {
        const key = settingRow.querySelector("[data-runtime-config-help-toggle]")?.dataset.runtimeConfigHelpToggle;
        const matches = !query || (settingRow.dataset.runtimeConfigSearch || "").includes(query);
        settingRow.hidden = !matches;
        if (matches) visible += 1;

        if (key) {
          const help = document.getElementById(`runtime-config-help-${key}`);
          const collection = document.getElementById(`runtime-collection-${key}`);
          const helpToggle = settingRow.querySelector("[data-runtime-config-help-toggle]");
          const manageToggle = settingRow.querySelector("[data-runtime-collection-manage]");
          if (help) help.hidden = !matches || helpToggle?.getAttribute("aria-expanded") !== "true";
          if (collection) collection.hidden = !matches || manageToggle?.getAttribute("aria-expanded") !== "true";
        }
      }
      total += settingRows.length;
      matched += visible;
      section.hidden = Boolean(query) && visible === 0;
      const count = section.querySelector("[data-runtime-config-section-count]");
      if (count) count.textContent = query ? `${visible} / ${settingRows.length}` : String(settingRows.length);
      if (query && visible) section.open = true;
    }

    if (!query && openBeforeSearch !== null) {
      for (const [section, wasOpen] of openBeforeSearch) section.open = wasOpen;
      openBeforeSearch = null;
    }
    if (searchCount) searchCount.textContent = query ? `${matched} / ${total} settings` : `${total} settings`;
    if (noResults) noResults.hidden = !query || matched > 0;
  };

  if (searchInput instanceof HTMLInputElement) {
    searchInput.addEventListener("input", filterSettings);
    filterSettings();
  }

  const closeScalarEditor = (editor, { restore = true } = {}) => {
    const input = editor.querySelector("[data-runtime-config-input]");
    const actionView = editor.querySelector("[data-runtime-config-action-view]");
    const actionEdit = editor.querySelector("[data-runtime-config-action-edit]");
    if (!input || !actionView || !actionEdit) return;
    if (restore) input.value = input.dataset.originalValue || "";
    editor.classList.remove("is-editing");
    actionEdit.hidden = true;
    actionView.hidden = false;
  };

  const bindScalarEditors = () => {
    for (const editor of document.querySelectorAll("[data-runtime-config-editor]")) {
      if (boundEditors.has(editor)) continue;
      boundEditors.add(editor);
      const input = editor.querySelector("[data-runtime-config-input]");
      const edit = editor.querySelector("[data-runtime-config-edit]");
      const cancel = editor.querySelector("[data-runtime-config-cancel]");
      const actionView = editor.querySelector("[data-runtime-config-action-view]");
      const actionEdit = editor.querySelector("[data-runtime-config-action-edit]");
      if (!input || !edit || !cancel || !actionView || !actionEdit) continue;

      if (input instanceof HTMLTextAreaElement && input.hasAttribute("data-runtime-json-input")) {
        const validateJson = () => {
          try {
            const parsed = JSON.parse(input.value);
            if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
              throw new Error("Expected a JSON object");
            }
            input.setCustomValidity("");
            return parsed;
          } catch {
            input.setCustomValidity("Enter a valid JSON object.");
            return null;
          }
        };
        input.addEventListener("input", validateJson);
        edit.addEventListener("click", validateJson);
        editor.querySelector("[data-runtime-json-format]")?.addEventListener("click", () => {
          const parsed = validateJson();
          if (parsed === null) input.reportValidity();
          else input.value = JSON.stringify(parsed, null, 2);
        });
      }

      edit.addEventListener("click", () => {
        editor.classList.add("is-editing");
        actionView.hidden = true;
        actionEdit.hidden = false;
        input.focus();
        if (input instanceof HTMLInputElement && input.type === "text") {
          input.select();
        }
      });

      const cancelEdit = () => {
        closeScalarEditor(editor);
        edit.focus();
      };
      cancel.addEventListener("click", cancelEdit);
      input.addEventListener("keydown", (event) => {
        if (event.key !== "Escape") return;
        event.preventDefault();
        cancelEdit();
      });
    }

  };

  const tableWraps = Array.from(document.querySelectorAll(".runtime-config-table-wrap"));
  let helpRows = Array.from(
    document.querySelectorAll("[data-runtime-config-help-row]"),
  );
  let helpButtons = Array.from(
    document.querySelectorAll("[data-runtime-config-help-toggle]"),
  );
  let collectionRows = Array.from(
    document.querySelectorAll("[data-runtime-collection-row]"),
  );
  let manageButtons = Array.from(
    document.querySelectorAll("[data-runtime-collection-manage]"),
  );

  const rowForKey = (key) =>
    collectionRows.find((row) => row.dataset.runtimeCollectionRow === key);

  const buttonForKey = (key) =>
    manageButtons.find((button) => button.dataset.runtimeCollectionManage === key);

  const availableExpandedRowWidth = (row) => {
    const tableWrap = row.closest(".runtime-config-table-wrap");
    return tableWrap instanceof HTMLElement ? Math.max(0, tableWrap.clientWidth - 24) : 0;
  };

  const sizeHelpRow = (row) => {
    const help = row.querySelector(".runtime-config-help");
    if (!(help instanceof HTMLElement)) return;
    const available = availableExpandedRowWidth(row);
    if (available > 0) {
      help.style.setProperty("--runtime-config-help-width", `${available}px`);
    }
  };

  const sizeCollectionEditor = (row) => {
    const editor = row.querySelector("[data-runtime-collection-editor]");
    if (!(editor instanceof HTMLElement)) return;
    const available = availableExpandedRowWidth(row);
    editor.style.setProperty(
      "--runtime-collection-editor-width",
      `${available}px`,
    );
  };

  const hideCollectionRow = (row, { restore = true } = {}) => {
    const editor = row.querySelector("[data-runtime-collection-editor]");
    if (!(editor instanceof HTMLElement)) return;
    const resetDraft = editor._resetCollectionDraft;
    if (restore && typeof resetDraft === "function") resetDraft();
    row.hidden = true;
    const key = row.dataset.runtimeCollectionRow;
    const button = key ? buttonForKey(key) : null;
    if (button) button.setAttribute("aria-expanded", "false");
  };

  const helpRowForKey = (key) =>
    helpRows.find((row) => row.dataset.runtimeConfigHelpRow === key);

  const bindHelpButtons = () => {
    for (const button of helpButtons) {
      if (boundEditors.has(button)) continue;
      boundEditors.add(button);
      button.addEventListener("click", () => {
        const key = button.dataset.runtimeConfigHelpToggle;
        if (!key) return;
        const row = helpRowForKey(key);
        if (!(row instanceof HTMLTableRowElement)) return;

        const opening = row.hidden;
        row.hidden = !opening;
        button.setAttribute("aria-expanded", opening ? "true" : "false");
        if (opening) sizeHelpRow(row);
      });
    }

  };

  const createEditableChip = (value, kind) => {
    const chip = document.createElement("span");
    chip.className = "runtime-collection-chip runtime-collection-chip-editable";
    chip.dataset.runtimeCollectionItem = "";
    chip.dataset.value = value;

    const code = document.createElement("code");
    code.textContent = kind === "prefixes" ? value.replaceAll(" ", "␠") : value;
    if (kind === "prefixes") code.title = "␠ = 공백";

    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "runtime-collection-chip-remove";
    remove.dataset.runtimeCollectionRemove = "";
    remove.setAttribute("aria-label", `Remove ${value}`);
    remove.textContent = "×";

    chip.append(code, remove);
    return chip;
  };

  const bindCollectionEditors = () => {
    for (const row of collectionRows) {
      if (boundEditors.has(row)) continue;
      boundEditors.add(row);
      const editor = row.querySelector("[data-runtime-collection-editor]");
      if (!(editor instanceof HTMLElement)) continue;

      const form = editor.matches("[data-runtime-collection-form]")
        ? editor
        : editor.querySelector("[data-runtime-collection-form]");
      const list = editor.querySelector("[data-runtime-collection-list]");
      const hiddenValue = editor.querySelector("[data-runtime-collection-value]");
      const addInput = editor.querySelector("[data-runtime-collection-add-input]");
      const addButton = editor.querySelector("[data-runtime-collection-add]");
      const clearButton = editor.querySelector("[data-runtime-collection-clear]");
      const cancelButton = editor.querySelector("[data-runtime-collection-cancel]");
      const saveButton = editor.querySelector("[data-runtime-collection-save]");
      const count = editor.querySelector("[data-runtime-collection-count]");
      const error = editor.querySelector("[data-runtime-collection-error]");

      if (
        !(form instanceof HTMLFormElement) ||
        !(list instanceof HTMLElement) ||
        !(hiddenValue instanceof HTMLInputElement) ||
        !(addInput instanceof HTMLInputElement) ||
        !(addButton instanceof HTMLButtonElement) ||
        !(cancelButton instanceof HTMLButtonElement) ||
        !(saveButton instanceof HTMLButtonElement) ||
        !(count instanceof HTMLElement) ||
        !(error instanceof HTMLElement)
      ) {
        continue;
      }

      const kind = editor.dataset.kind || "";
      const maxItems = Number.parseInt(editor.dataset.maxItems || "0", 10);
      const emptyAllowed = editor.dataset.emptyAllowed === "true";
      const initialItems = Array.from(
        list.querySelectorAll("[data-runtime-collection-item]"),
        (item) => item.dataset.value || "",
      );
      let draft = [...initialItems];

      const sameAsInitial = () =>
        draft.length === initialItems.length &&
        draft.every((value, index) => value === initialItems[index]);

      const showError = (message = "") => {
        error.textContent = message;
        error.hidden = !message;
      };

      const sync = () => {
        list.replaceChildren(...draft.map((value) => createEditableChip(value, kind)));
        hiddenValue.value = draft.join(", ");
        count.textContent = `${draft.length} ${draft.length === 1 ? "item" : "items"}`;
        const invalidEmpty = !emptyAllowed && draft.length === 0;
        saveButton.disabled = sameAsInitial() || invalidEmpty;
        showError(invalidEmpty ? "이 설정은 최소 한 개의 값이 필요합니다." : "");
      };

      const normalizeNewItem = (raw) => {
        const value = kind === "prefixes" ? raw.trimStart() : raw.trim();
        if (kind === "discord_ids" && /^\d+$/.test(value)) {
          try {
            return BigInt(value).toString();
          } catch (_) {
            return value;
          }
        }
        return value;
      };

      const validateNewItem = (value) => {
        if (!value) return "값을 입력해 주세요.";
        if (draft.includes(value)) return "이미 목록에 있는 값입니다.";
        if (maxItems > 0 && draft.length >= maxItems) {
          return `최대 ${maxItems}개까지 추가할 수 있습니다.`;
        }

        if (kind === "prefixes") {
          if (value.includes(",")) return "접두어 하나에는 쉼표를 사용할 수 없습니다.";
          if (value.length > 32) return "접두어는 32자 이하여야 합니다.";
          if (/[\r\n\0]/.test(value)) return "접두어에는 줄바꿈이나 NUL을 사용할 수 없습니다.";
        } else if (kind === "discord_ids") {
          if (!/^\d+$/.test(value)) return "Discord ID는 양의 정수여야 합니다.";
          try {
            if (BigInt(value) <= 0n) return "Discord ID는 양의 정수여야 합니다.";
          } catch (_) {
            return "Discord ID 형식이 올바르지 않습니다.";
          }
        }
        return "";
      };

      const addItem = () => {
        const value = normalizeNewItem(addInput.value);
        const message = validateNewItem(value);
        if (message) {
          showError(message);
          addInput.focus();
          return;
        }
        draft.push(value);
        addInput.value = "";
        sync();
        addInput.focus();
      };

      editor._resetCollectionDraft = () => {
        draft = [...initialItems];
        addInput.value = "";
        sync();
      };

      addButton.addEventListener("click", addItem);

      addInput.addEventListener("keydown", (event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          addItem();
        } else if (event.key === "Escape") {
          event.preventDefault();
          hideCollectionRow(row);
          const key = row.dataset.runtimeCollectionRow;
          const button = key ? buttonForKey(key) : null;
          if (button) button.focus();
        }
      });

      list.addEventListener("click", (event) => {
        const target = event.target;
        if (!(target instanceof Element)) return;
        const remove = target.closest("[data-runtime-collection-remove]");
        if (!(remove instanceof HTMLElement)) return;
        const chip = remove.closest("[data-runtime-collection-item]");
        if (!(chip instanceof HTMLElement)) return;
        const value = chip.dataset.value || "";
        const index = draft.indexOf(value);
        if (index < 0) return;
        draft.splice(index, 1);
        sync();
      });

      if (clearButton instanceof HTMLButtonElement) {
        clearButton.addEventListener("click", () => {
          draft = [];
          sync();
        });
      }

      cancelButton.addEventListener("click", () => {
        hideCollectionRow(row);
        const key = row.dataset.runtimeCollectionRow;
        const button = key ? buttonForKey(key) : null;
        if (button) button.focus();
      });

      form.addEventListener("submit", (event) => {
        if (!emptyAllowed && draft.length === 0) {
          event.preventDefault();
          showError("이 설정은 최소 한 개의 값이 필요합니다.");
          return;
        }
        hiddenValue.value = draft.join(", ");
      });

      sync();
    }

  };

  const bindManageButtons = () => {
    for (const button of manageButtons) {
      if (boundEditors.has(button)) continue;
      boundEditors.add(button);
      button.addEventListener("click", () => {
        const key = button.dataset.runtimeCollectionManage;
        if (!key) return;
        const row = rowForKey(key);
        if (!row) return;

        if (!row.hidden) {
          hideCollectionRow(row);
          return;
        }

        row.hidden = false;
        sizeCollectionEditor(row);
        button.setAttribute("aria-expanded", "true");
        const addInput = row.querySelector("[data-runtime-collection-add-input]");
        if (addInput instanceof HTMLInputElement) addInput.focus();
      });
    }

  };

  const bindEditors = () => {
    helpRows = Array.from(document.querySelectorAll("[data-runtime-config-help-row]"));
    helpButtons = Array.from(document.querySelectorAll("[data-runtime-config-help-toggle]"));
    collectionRows = Array.from(document.querySelectorAll("[data-runtime-collection-row]"));
    manageButtons = Array.from(document.querySelectorAll("[data-runtime-collection-manage]"));
    bindScalarEditors();
    bindHelpButtons();
    bindCollectionEditors();
    bindManageButtons();
    for (const row of helpRows) if (!row.hidden) sizeHelpRow(row);
    for (const row of collectionRows) if (!row.hidden) sizeCollectionEditor(row);
  };
  bindEditors();
  document.addEventListener("runtime-config:refresh", bindEditors);

  if (tableWraps.length && "ResizeObserver" in window) {
    const observer = new ResizeObserver(() => {
      for (const row of helpRows) {
        if (!row.hidden) sizeHelpRow(row);
      }
      for (const row of collectionRows) {
        if (!row.hidden) sizeCollectionEditor(row);
      }
    });
    for (const tableWrap of tableWraps) observer.observe(tableWrap);
  } else {
    window.addEventListener("resize", () => {
      for (const row of helpRows) {
        if (!row.hidden) sizeHelpRow(row);
      }
      for (const row of collectionRows) {
        if (!row.hidden) sizeCollectionEditor(row);
      }
    });
  }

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
        // Retry transient dashboard read failures during the short watch window.
      }

      await new Promise((resolve) => window.setTimeout(resolve, 250));
    }

    notice.textContent =
      `Admin command #${commandId}가 아직 처리 중입니다. 잠시 후 새로고침하면 상태를 확인할 수 있습니다.`;
  };

  void poll();
})();
