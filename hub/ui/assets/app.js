(() => {
  const state = {
    games: [],
    extraDirs: [],
    moduleUpdates: {},
    drafts: [],
    modules: [],
    catalog: [],
    compatibility: null,
    providers: [],
    defaultProviderId: null,
    selectedGame: null,
    preview: null,
    customSandboxDir: null,
    currentDraft: null,
    selectedProviderId: null,
  };

  async function callApi(method, ...args) {
    if (window.pywebview || !window.__PALIM_TOKEN__) {
      if (!window.pywebview || !window.pywebview.api || typeof window.pywebview.api[method] !== "function") {
        return { ok: false, error: `Метод API '${method}' недоступен в окне WebView2.` };
      }
      try {
        const res = await window.pywebview.api[method](...args);
        if (res && typeof res === "object") {
          return res;
        }
        return { ok: false, error: `Некорректный ответ от метода API '${method}'.` };
      } catch (err) {
        return { ok: false, error: err && err.message ? err.message : String(err) };
      }
    }
    try {
      const headers = {
        "Content-Type": "application/json",
        "X-Palim-Token": window.__PALIM_TOKEN__,
      };
      const resp = await fetch(`/api/${encodeURIComponent(method)}`, {
        method: "POST",
        headers,
        body: JSON.stringify({ args }),
      });
      const data = await resp.json();
      if (!resp.ok && data && typeof data === "object" && !data.error) {
        return { ok: false, error: `Ошибка сервера HTTP ${resp.status}` };
      }
      return data;
    } catch (err) {
      return { ok: false, error: err && err.message ? err.message : String(err) };
    }
  }

  function showToast(msg, kind = "ok") {
    const box = document.getElementById("toast-box");
    box.textContent = msg;
    box.className = `toast ${kind}`;
    box.classList.remove("hidden");
  }

  function clearToast() {
    document.getElementById("toast-box").classList.add("hidden");
  }

  function fmtBytes(bytes) {
    if (bytes == null || Number.isNaN(bytes)) return "—";
    const mb = bytes / (1024 * 1024);
    if (mb < 1024) return `${mb.toFixed(1)} МБ`;
    return `${(mb / 1024).toFixed(2)} ГБ`;
  }

  function switchScreen(screenId) {
    clearToast();
    document.querySelectorAll(".screen").forEach((el) => el.classList.remove("active"));
    document.getElementById(screenId).classList.add("active");
    document.querySelectorAll(".step-pill").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.screen === screenId);
    });
  }

  function updateDotnetBanner(dotnet) {
    const dot = document.getElementById("dotnet-dot");
    const txt = document.getElementById("dotnet-text");
    const btn = document.getElementById("btn-install-dotnet");
    if (dotnet && dotnet.meets_requirement) {
      dot.className = "dot ok";
      txt.textContent = `.NET SDK ${dotnet.version} готов`;
      btn.classList.add("hidden");
    } else {
      dot.className = "dot fail";
      txt.textContent = dotnet && dotnet.installed
        ? `.NET SDK ${dotnet.version} (нужен 8.0+)`
        : ".NET SDK 8.0+ не найден";
      btn.classList.remove("hidden");
    }
  }

  function renderDrafts() {
    const section = document.getElementById("drafts-section");
    const list = document.getElementById("drafts-list");
    list.innerHTML = "";
    if (!state.drafts.length) {
      section.classList.add("hidden");
      return;
    }
    section.classList.remove("hidden");
    for (const d of state.drafts) {
      const card = document.createElement("div");
      card.className = "card";
      const badge = d.status === "promoted"
        ? `<span class="badge badge-info">Проект</span>`
        : `<span class="badge badge-ok">Черновик</span>`;
      card.innerHTML = `
        <div class="card-title-row">
          <div class="card-title">${escapeHtml(d.mod_name || d.draft_id)}</div>
          ${badge}
        </div>
        <div class="muted small">${escapeHtml(d.game_name)} • режим: ${escapeHtml(d.sandbox_mode)}</div>
        <div class="row-between">
          <button class="btn btn-primary btn-sm" data-open="${escapeHtml(d.draft_id)}">Продолжить</button>
          <button class="btn btn-danger-outline btn-sm" data-del="${escapeHtml(d.draft_id)}">Удалить</button>
        </div>
      `;
      card.querySelector("[data-open]").addEventListener("click", () => openDraftScreen(d.draft_id));
      card.querySelector("[data-del]").addEventListener("click", () => openDeleteModal(d));
      list.appendChild(card);
    }
  }

  function renderGames() {
    const grid = document.getElementById("games-grid");
    const label = document.getElementById("games-count-label");
    grid.innerHTML = "";
    label.textContent = `Найдено: ${state.games.length}`;
    if (!state.games.length) {
      grid.innerHTML = `<div class="muted">Игры для подключённых модулей в Steam не найдены. Нажмите «+ Добавить папку вручную», чтобы указать папку игры.</div>`;
      return;
    }
    for (const g of state.games) {
      const card = document.createElement("div");
      card.className = `card ${g.supported ? "" : "disabled"}`;
      const runtimeLabel = g.runtime && g.runtime !== "unknown"
        ? String(g.runtime).toUpperCase()
        : (g.engine ? String(g.engine).toUpperCase() : "UNKNOWN");
      const archLabel = g.arch && g.arch !== "unknown" ? ` ${g.arch}` : "";
      const badge = g.supported
        ? `<span class="badge badge-ok">${escapeHtml(runtimeLabel)}${escapeHtml(archLabel)}</span>`
        : `<span class="badge badge-stop">${escapeHtml(runtimeLabel)} (не поддерживается)</span>`;
      const metaParts = [];
      if (g.module_name || g.engine) {
        metaParts.push(escapeHtml(g.module_name || g.engine));
      }
      if (g.unity_version && g.unity_version !== "unknown") {
        metaParts.push(escapeHtml(g.unity_version));
      }
      const reasonLine = !g.supported && g.reason
        ? `<div class="muted small">${escapeHtml(g.reason)}</div>`
        : "";
      card.innerHTML = `
        <div class="card-title-row">
          <div class="card-title">${escapeHtml(g.name)}</div>
          ${badge}
        </div>
        <div class="muted small">${metaParts.join(" • ") || "Распознано модулем"}</div>
        <div class="muted small">${escapeHtml(g.game_dir)}</div>
        ${reasonLine}
        <div class="row-end">
          <button class="btn ${g.supported ? "btn-primary" : "btn-secondary"} btn-sm" ${g.supported ? "" : "disabled"}>
            ${g.supported ? "Создать мод" : "Пока недоступно"}
          </button>
        </div>
      `;
      if (g.supported) {
        card.querySelector("button").addEventListener("click", () => startSetupForGame(g));
      }
      grid.appendChild(card);
    }
  }

  async function refreshGamesAndDrafts() {
    const [initRes, scanRes] = await Promise.all([
      callApi("get_initial_state"),
      callApi("scan_games", state.extraDirs),
    ]);
    if (initRes.ok) {
      state.drafts = initRes.drafts || [];
      state.modules = initRes.modules || [];
      state.catalog = initRes.catalog || [];
      state.compatibility = initRes.compatibility || null;
      state.providers = initRes.providers || [];
      state.defaultProviderId = initRes.default_provider_id || null;
      if (state.currentDraft && state.currentDraft.draft_id) {
        const refreshed = state.drafts.find((d) => d.draft_id === state.currentDraft.draft_id);
        if (refreshed) {
          state.currentDraft = refreshed;
        }
      }
      updateModulesBadge();
      updateDotnetBanner(initRes.dotnet);
      renderOnboardingBanner(initRes.dotnet);
      renderDrafts();
    } else {
      showToast(initRes.error || "Ошибка загрузки состояния Palimpsest", "error");
    }
    if (scanRes.ok) {
      state.games = scanRes.games || [];
      renderGames();
    } else {
      showToast(scanRes.error || "Ошибка сканирования игр", "error");
    }
  }

  async function startSetupForGame(game) {
    state.selectedGame = game;
    state.customSandboxDir = null;
    document.getElementById("nav-step-2").disabled = false;
    document.getElementById("setup-game-title").textContent = `Песочница для ${game.name}`;
    const setupMeta = [game.module_name || game.engine, game.unity_version !== "unknown" ? game.unity_version : "", game.arch !== "unknown" ? game.arch : ""]
      .filter(Boolean)
      .join(", ");
    document.getElementById("setup-game-meta").textContent = setupMeta ? `${game.game_dir} (${setupMeta})` : game.game_dir;
    document.querySelector('input[name="sandbox-mode"][value="auto"]').checked = true;
    document.getElementById("input-mod-name").value = "";
    document.getElementById("input-sandbox-dir").value = "";
    document.getElementById("input-save-dir").value = "";
    switchScreen("screen-setup");
    await refreshSandboxPreview();
  }

  async function refreshSandboxPreview() {
    if (!state.selectedGame) return;
    const mode = document.querySelector('input[name="sandbox-mode"]:checked').value;
    const customSb = state.customSandboxDir;
    const customSave = document.getElementById("input-save-dir").value.trim() || null;

    const res = await callApi("prepare_sandbox_preview", state.selectedGame.game_dir, {
      module_id: state.selectedGame.module_id || null,
      sandbox_dir: customSb,
      mode,
      explicit_save_dir: customSave,
    });
    if (!res.ok) {
      showToast(res.error || "Не удалось рассчитать параметры песочницы", "error");
      return;
    }
    state.preview = res;
    const fp = res.footprint;
    const modInput = document.getElementById("input-mod-name");
    if (!modInput.value.trim()) modInput.value = res.suggested_mod_name || "MyGameMod";
    if (!state.customSandboxDir) {
      document.getElementById("input-sandbox-dir").value = fp.sandbox_dir;
    }
    document.getElementById("math-game-size").textContent = fmtBytes(fp.game_size_bytes);
    document.getElementById("math-mode").textContent = fp.effective_mode === "hardlink" ? "Hardlink (общие файлы)" : "Полная копия";
    document.getElementById("math-need").textContent = fmtBytes(fp.estimated_bytes);
    document.getElementById("math-free").textContent = fmtBytes(fp.remaining_bytes);

    const warnBox = document.getElementById("math-warning");
    if (!fp.enough_space) {
      warnBox.textContent = "Недостаточно места на выбранном диске!";
      warnBox.classList.remove("hidden");
    } else if (fp.fallback_reason) {
      warnBox.textContent = fp.fallback_reason;
      warnBox.classList.remove("hidden");
    } else {
      warnBox.classList.add("hidden");
    }

    const sv = res.saves;
    document.getElementById("saves-discovery-msg").textContent = sv.message || "";
    if (sv.save_dir) {
      document.getElementById("input-save-dir").value = sv.save_dir;
    }
    const candBox = document.getElementById("saves-candidates-box");
    const candList = document.getElementById("saves-candidates-list");
    candList.innerHTML = "";
    if (sv.status === "ambiguous" && sv.candidates && sv.candidates.length) {
      candBox.classList.remove("hidden");
      for (const c of sv.candidates) {
        const b = document.createElement("button");
        b.className = "chip";
        b.textContent = c;
        b.addEventListener("click", () => {
          document.getElementById("input-save-dir").value = c;
          refreshSandboxPreview();
        });
        candList.appendChild(b);
      }
    } else {
      candBox.classList.add("hidden");
    }
  }

  async function onCreateDraft() {
    if (!state.selectedGame) return;
    const btn = document.getElementById("btn-create-draft");
    btn.disabled = true;
    btn.textContent = "Подготовка песочницы и среды...";
    try {
      const payload = {
        game_dir: state.selectedGame.game_dir,
        module_id: state.selectedGame.module_id || null,
        mod_name: document.getElementById("input-mod-name").value.trim(),
        sandbox_dir: state.customSandboxDir,
        sandbox_mode: document.querySelector('input[name="sandbox-mode"]:checked').value,
        save_dir: document.getElementById("input-save-dir").value.trim() || null,
        save_mode: document.querySelector('input[name="save-mode"]:checked').value,
        run_index: document.getElementById("chk-run-index").checked,
      };
      const res = await callApi("create_draft_wizard", payload);
      if (!res.ok) {
        showToast(res.error || "Ошибка создания песочницы", "error");
        return;
      }
      await refreshGamesAndDrafts();
      await openDraftScreen(res.draft.draft_id);
      showToast("Песочница и черновик готовы!");
    } finally {
      btn.disabled = false;
      btn.textContent = "Установить всё и создать черновик";
    }
  }

  async function openDraftScreen(draftId) {
    const res = await callApi("get_draft_details", draftId);
    if (!res.ok) {
      showToast(res.error || "Не удалось открыть черновик", "error");
      return;
    }
    const d = res.draft;
    state.currentDraft = d;
    state.providers = res.providers || state.providers;
    state.selectedProviderId =
      d.provider_id ||
      state.defaultProviderId ||
      (state.providers.find((p) => p.installed)?.provider_id || null);

    document.getElementById("nav-step-3").disabled = false;
    document.getElementById("draft-title").textContent = `${d.mod_name} (${d.game_name})`;
    document.getElementById("draft-subtitle").textContent = `Песочница: ${d.sandbox_dir}`;
    document.getElementById("input-brief").value = d.brief_text || "";
    document.getElementById("btn-restore-saves").classList.toggle("hidden", !res.saves_backup?.has_backup);

    updateNextBanner(d);
    renderProviders();
    renderTechDetails(d);
    switchScreen("screen-draft");
    await refreshLog();
  }

  function updateNextBanner(d) {
    const txt = document.getElementById("next-steps-text");
    if (!d.brief_text) {
      txt.textContent = "Шаг 1: опишите идею мода ниже и выберите ИИ-инструмент, затем нажмите «Запустить выбранный ИИ».";
    } else if (!d.has_built_dll) {
      txt.textContent = "Шаг 2: после правок кода ИИ-агентом нажмите «Собрать мод (.NET)» и «Запустить игру».";
    } else if (!d.has_log) {
      txt.textContent = "Шаг 3: мод собран! Запустите игру в тестовом окне, чтобы проверить работу и логи.";
    } else {
      txt.textContent = "Мод протестирован! Можно дорабатывать через ИИ или нажать «Экспорт / Опубликовать» вверху.";
    }
  }

  function renderProviders() {
    const box = document.getElementById("providers-list");
    box.innerHTML = "";
    for (const p of state.providers) {
      const card = document.createElement("div");
      const isSelected = state.selectedProviderId === p.provider_id;
      card.className = `card ${isSelected ? "selected" : ""} ${p.installed ? "" : "disabled"}`;
      const badge = p.installed
        ? `<span class="badge badge-ok">${p.kind === "cli" ? "CLI" : "IDE"} готов</span>`
        : `<span class="badge badge-warn">Не найден</span>`;
      card.innerHTML = `
        <div class="card-title-row">
          <div class="card-title">${escapeHtml(p.display_name)}</div>
          ${badge}
        </div>
        <div class="muted small">${escapeHtml(p.auth_hint)}</div>
      `;
      card.addEventListener("click", () => {
        state.selectedProviderId = p.provider_id;
        renderProviders();
      });
      box.appendChild(card);
    }
    const chosen = state.providers.find((p) => p.provider_id === state.selectedProviderId);
    document.getElementById("btn-launch-ai").disabled = !(chosen && chosen.installed);
  }

  function renderTechDetails(d) {
    document.getElementById("tech-details-box").innerHTML = `
      <div><strong>Draft ID:</strong> <code>${escapeHtml(d.draft_id)}</code></div>
      <div><strong>Папка черновика:</strong> <code>${escapeHtml(d.draft_dir)}</code></div>
      <div><strong>Оригинал (Read-Only):</strong> <code>${escapeHtml(d.original_game_dir)}</code></div>
      <div><strong>Песочница (${escapeHtml(d.sandbox_mode)}):</strong> <code>${escapeHtml(d.sandbox_dir)}</code></div>
      <div><strong>DevMCP порт:</strong> <code>${escapeHtml(String(d.devmcp_port))}</code> | <strong>Steam AppID:</strong> <code>${escapeHtml(d.steam_appid || "нет")}</code></div>
    `;
  }

  async function refreshLog() {
    if (!state.currentDraft) return;
    const res = await callApi("read_draft_log", state.currentDraft.draft_id, 200);
    if (!res.ok) return;
    const status = document.getElementById("log-status");
    const out = document.getElementById("log-output");
    if (!res.exists) {
      status.textContent = "Лог рантайма пока не создан (запустите игру).";
      out.textContent = "Запустите игру в песочнице, чтобы увидеть вывод рантайма и модов.";
      return;
    }
    status.textContent = `Строк: ${res.total_lines} | Ошибок: ${res.error_count}`;
    out.textContent = res.content || "(лог пуст)";
  }

  async function searchIndex() {
    if (!state.currentDraft) return;
    const query = document.getElementById("input-index-query").value;
    const res = await callApi("read_index_llm", state.currentDraft.draft_id, query, 250);
    if (!res.ok) {
      showToast(res.error, "error");
      return;
    }
    const out = document.getElementById("index-output");
    if (!res.exists) {
      out.textContent = "База знаний INDEX-LLM.md ещё не создана для этого черновика.";
      return;
    }
    out.textContent = res.content || "Совпадений не найдено.";
  }

  function clearExportStatus() {
    const box = document.getElementById("export-modal-status");
    if (box) {
      box.textContent = "";
      box.className = "toast hidden";
    }
  }

  function showExportStatus(msg, kind = "error") {
    const box = document.getElementById("export-modal-status");
    if (box) {
      box.textContent = msg;
      box.className = `toast ${kind}`;
      box.classList.remove("hidden");
    }
    showToast(msg, kind);
  }

  function setExportBusy(busy, activeBtnId = null, busyLabel = null) {
    const zipBtn = document.getElementById("btn-export-zip");
    const promBtn = document.getElementById("btn-promote-github");
    const closeBtn = document.getElementById("btn-close-export");
    zipBtn.disabled = busy;
    promBtn.disabled = busy;
    closeBtn.disabled = busy;
    if (!busy) {
      zipBtn.textContent = "Скинуть другу / опубликовать (.zip)";
      promBtn.textContent = "Повысить до проекта (для GitHub)";
    } else if (activeBtnId && busyLabel) {
      document.getElementById(activeBtnId).textContent = busyLabel;
    }
  }

  async function openExportModal() {
    if (!state.currentDraft || !state.currentDraft.draft_id) {
      showToast("Черновик не выбран — выберите набросок или обновите список.", "error");
      return;
    }
    clearExportStatus();
    setExportBusy(false);
    const desc = state.currentDraft.brief_text || "";
    document.getElementById("export-desc").value = desc;
    const warnBox = document.getElementById("pre-export-warnings");
    warnBox.innerHTML = "";
    try {
      const res = await callApi("pre_export_check", state.currentDraft.draft_id, desc);
      if (res.ok && res.report && res.report.warnings.length) {
        for (const w of res.report.warnings) {
          const div = document.createElement("div");
          div.className = "warn-banner";
          div.textContent = w.message;
          warnBox.appendChild(div);
        }
      } else if (!res.ok) {
        showExportStatus(res.error || "Не удалось выполнить предварительную проверку экспорта.", "error");
      }
    } catch (err) {
      showExportStatus(err && err.message ? err.message : String(err), "error");
    }
    document.getElementById("modal-export").classList.remove("hidden");
  }

  function openDeleteModal(draft) {
    state.pendingDeleteDraft = draft;
    document.getElementById("delete-restore-wrap").classList.toggle("hidden", !draft.has_saves_backup);
    document.getElementById("modal-delete").classList.remove("hidden");
  }

  function escapeHtml(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  // Event wiring
  document.getElementById("btn-rescan").addEventListener("click", refreshGamesAndDrafts);
  document.getElementById("btn-add-folder").addEventListener("click", async () => {
    const picked = await callApi("pick_folder", "Выберите папку с игрой или библиотеку игр");
    if (!picked.ok) {
      showToast(picked.error || "Диалог выбора недоступен", "error");
      return;
    }
    if (picked.path) {
      state.extraDirs.push(picked.path);
      await refreshGamesAndDrafts();
    }
  });

  document.getElementById("btn-install-dotnet").addEventListener("click", async () => {
    const btn = document.getElementById("btn-install-dotnet");
    btn.disabled = true;
    btn.textContent = "Установка...";
    const res = await callApi("install_dotnet");
    btn.disabled = false;
    btn.textContent = "Установить необходимое";
    if (res.ok && res.sdk) {
      updateDotnetBanner(res.sdk);
      renderOnboardingBanner(res.sdk);
      showToast(res.message || ".NET SDK проверен", res.ok ? "ok" : "error");
    } else {
      showToast((res && res.message) || res.error || "Установите .NET SDK 8 вручную", "error");
    }
  });

  document.querySelectorAll(".step-pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (!btn.disabled) switchScreen(btn.dataset.screen);
    });
  });
  document.getElementById("btn-back-to-games").addEventListener("click", () => switchScreen("screen-games"));
  document.getElementById("btn-back-from-draft").addEventListener("click", async () => {
    await refreshGamesAndDrafts();
    switchScreen("screen-games");
  });

  document.querySelectorAll('input[name="sandbox-mode"]').forEach((r) => {
    r.addEventListener("change", refreshSandboxPreview);
  });
  document.getElementById("input-sandbox-dir").addEventListener("change", async (ev) => {
    state.customSandboxDir = ev.target.value.trim() || null;
    await refreshSandboxPreview();
  });
  document.getElementById("btn-change-sandbox-dir").addEventListener("click", async () => {
    const picked = await callApi("pick_folder", "Выберите папку для песочницы игры");
    if (!picked.ok) {
      showToast(picked.error || "Введите путь к песочнице вручную в поле выше", "error");
      return;
    }
    if (picked.path) {
      state.customSandboxDir = picked.path;
      document.getElementById("input-sandbox-dir").value = picked.path;
      await refreshSandboxPreview();
    }
  });
  document.getElementById("btn-pick-save-dir").addEventListener("click", async () => {
    const picked = await callApi("pick_folder", "Выберите папку сохранений игры");
    if (!picked.ok) {
      showToast(picked.error || "Введите путь к сохранениям вручную в поле выше", "error");
      return;
    }
    if (picked.path) {
      document.getElementById("input-save-dir").value = picked.path;
      await refreshSandboxPreview();
    }
  });
  document.getElementById("btn-create-draft").addEventListener("click", onCreateDraft);

  document.querySelectorAll("#brief-chips .chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      document.getElementById("input-brief").value = chip.dataset.text;
    });
  });

  document.getElementById("btn-save-brief").addEventListener("click", async () => {
    if (!state.currentDraft) return;
    const text = document.getElementById("input-brief").value;
    const res = await callApi("save_draft_brief", state.currentDraft.draft_id, text, state.selectedProviderId);
    if (res.ok) {
      state.currentDraft = res.draft;
      updateNextBanner(res.draft);
      showToast("Брифинг сохранён.");
    } else {
      showToast(res.error, "error");
    }
  });

  document.getElementById("btn-launch-ai").addEventListener("click", async () => {
    if (!state.currentDraft || !state.selectedProviderId) return;
    const brief = document.getElementById("input-brief").value;
    const res = await callApi("launch_ai_provider", state.currentDraft.draft_id, state.selectedProviderId, brief, false);
    if (res.ok) {
      state.currentDraft = res.draft;
      const launch = res.launch || {};
      if (launch.clipboard_text && navigator.clipboard && navigator.clipboard.writeText) {
        try {
          await navigator.clipboard.writeText(launch.clipboard_text);
        } catch (_) {}
      }
      if (launch.manual_steps_hint) {
        document.getElementById("next-steps-text").textContent = launch.manual_steps_hint;
        showToast(launch.manual_steps_hint);
      } else {
        showToast(`Запущен ${launch.display_name}.`);
      }
    } else {
      showToast(res.error, "error");
    }
  });

  document.getElementById("btn-open-draft-dir").addEventListener("click", async () => {
    if (!state.currentDraft) return;
    await callApi("open_path_in_explorer", state.currentDraft.draft_dir);
  });

  document.getElementById("btn-build-mod").addEventListener("click", async () => {
    if (!state.currentDraft || !state.currentDraft.draft_id) {
      showToast("Черновик не выбран — выберите набросок.", "error");
      return;
    }
    const btn = document.getElementById("btn-build-mod");
    btn.disabled = true;
    btn.textContent = "Сборка...";
    try {
      const res = await callApi("build_draft_mod", state.currentDraft.draft_id, true);
      if (res.ok) {
        showToast("Мод успешно собран и установлен в песочницу!");
        await openDraftScreen(state.currentDraft.draft_id);
      } else {
        showToast(res.error || "Ошибка сборки мода", "error");
      }
    } finally {
      btn.disabled = false;
      btn.textContent = "Собрать мод (.NET)";
    }
  });

  document.getElementById("btn-launch-game").addEventListener("click", async () => {
    if (!state.currentDraft) return;
    const res = await callApi("launch_draft_game", state.currentDraft.draft_id);
    if (res.ok) {
      showToast("Игра запущена в песочнице.");
    } else {
      showToast(res.error, "error");
    }
  });

  document.getElementById("btn-stop-game").addEventListener("click", async () => {
    if (!state.currentDraft) return;
    const res = await callApi("stop_draft_game", state.currentDraft.draft_id);
    if (res.ok) {
      showToast(`Остановлено процессов: ${res.stopped_count}`);
      await refreshLog();
    } else {
      showToast(res.error, "error");
    }
  });

  document.getElementById("btn-restore-saves").addEventListener("click", async () => {
    if (!state.currentDraft) return;
    const res = await callApi("restore_draft_saves", state.currentDraft.draft_id);
    if (res.ok) {
      showToast("Исходные сохранения восстановлены из резервной копии.");
    } else {
      showToast(res.error, "error");
    }
  });

  document.getElementById("btn-refresh-log").addEventListener("click", refreshLog);
  document.getElementById("btn-search-index").addEventListener("click", searchIndex);

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-pane").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      document.getElementById(btn.dataset.tab).classList.add("active");
    });
  });

  document.getElementById("btn-open-export").addEventListener("click", openExportModal);
  document.getElementById("btn-close-export").addEventListener("click", () => {
    document.getElementById("modal-export").classList.add("hidden");
  });

  document.getElementById("btn-export-zip").addEventListener("click", async () => {
    if (!state.currentDraft || !state.currentDraft.draft_id) {
      showExportStatus("Черновик не выбран — закройте окно и выберите набросок.", "error");
      return;
    }
    clearExportStatus();
    setExportBusy(true, "btn-export-zip", "Выбор файла...");
    try {
      const picked = await callApi("pick_save_zip", `${state.currentDraft.mod_name || "Mod"}.zip`);
      if (!picked.ok) {
        showExportStatus(picked.error || "Не удалось выбрать путь для ZIP.", "error");
        return;
      }
      if (!picked.path) {
        showExportStatus("Сохранение ZIP отменено.", "info");
        return;
      }
      setExportBusy(true, "btn-export-zip", "Сборка и упаковка ZIP...");
      const res = await callApi("export_draft_zip", state.currentDraft.draft_id, picked.path, {
        description: document.getElementById("export-desc").value,
        author: document.getElementById("export-author").value,
        include_bepinex: document.getElementById("export-include-bepinex").checked,
        include_source: document.getElementById("export-include-source").checked,
        include_license: document.getElementById("export-include-license").checked,
      });
      if (!res.ok) {
        showExportStatus(res.error || "Ошибка при сборке и экспорте ZIP.", "error");
        return;
      }
      if (res.draft) {
        state.currentDraft = res.draft;
        updateNextBanner(res.draft);
      }
      document.getElementById("modal-export").classList.add("hidden");
      showToast(`ZIP-архив создан: ${res.export.zip_path}`, "ok");
    } catch (err) {
      showExportStatus(err && err.message ? err.message : String(err), "error");
    } finally {
      setExportBusy(false);
    }
  });

  document.getElementById("btn-promote-github").addEventListener("click", async () => {
    if (!state.currentDraft || !state.currentDraft.draft_id) {
      showExportStatus("Черновик не выбран — закройте окно и выберите набросок.", "error");
      return;
    }
    clearExportStatus();
    setExportBusy(true, "btn-promote-github", "Выбор папки...");
    try {
      const picked = await callApi("pick_folder", "Выберите пустую папку для постоянного проекта (GitHub)");
      if (!picked.ok) {
        showExportStatus(picked.error || "Не удалось выбрать папку назначения.", "error");
        return;
      }
      if (!picked.path) {
        showExportStatus("Выбор папки отменён.", "info");
        return;
      }
      setExportBusy(true, "btn-promote-github", "Перенос и проверка проекта...");
      const res = await callApi("promote_draft", state.currentDraft.draft_id, picked.path, {
        description: document.getElementById("export-desc").value,
        author: document.getElementById("export-author").value,
        include_license: document.getElementById("export-include-license").checked,
      });
      if (!res.ok) {
        showExportStatus(res.error || "Ошибка при повышении проекта.", "error");
        return;
      }
      if (res.draft) {
        state.currentDraft = res.draft;
        updateNextBanner(res.draft);
      }
      document.getElementById("modal-export").classList.add("hidden");
      showToast(`Проект повышен и очищен: ${res.promote.target_dir}`, "ok");
      await refreshGamesAndDrafts();
    } catch (err) {
      showExportStatus(err && err.message ? err.message : String(err), "error");
    } finally {
      setExportBusy(false);
    }
  });

  document.getElementById("btn-delete-draft").addEventListener("click", () => {
    if (state.currentDraft) openDeleteModal(state.currentDraft);
  });
  document.getElementById("btn-close-delete").addEventListener("click", () => {
    document.getElementById("modal-delete").classList.add("hidden");
  });
  document.getElementById("btn-cancel-delete").addEventListener("click", () => {
    document.getElementById("modal-delete").classList.add("hidden");
  });
  document.getElementById("btn-confirm-delete").addEventListener("click", async () => {
    const target = state.pendingDeleteDraft || state.currentDraft;
    if (!target) return;
    const restore = document.getElementById("delete-restore-saves").checked && target.has_saves_backup;
    const res = await callApi("delete_draft_item", target.draft_id, { restore_saves: restore });
    document.getElementById("modal-delete").classList.add("hidden");
    if (res.ok) {
      if (state.currentDraft && state.currentDraft.draft_id === target.draft_id) {
        state.currentDraft = null;
        document.getElementById("nav-step-3").disabled = true;
        switchScreen("screen-games");
      }
      await refreshGamesAndDrafts();
      showToast("Черновик и песочница удалены.");
    } else {
      showToast(res.error, "error");
    }
  });

  function updateModulesBadge() {
    const btn = document.getElementById("btn-open-modules");
    if (!btn) return;
    const count = state.modules.length;
    btn.textContent = `Модули: ${count}`;
  }

  function renderOnboardingBanner(dotnet) {
    const banner = document.getElementById("turnkey-onboarding-banner");
    const txt = document.getElementById("onboarding-status-text");
    const btnsBox = document.getElementById("onboarding-catalog-buttons");
    if (!banner) return;
    const needsModule = !state.modules.length;
    banner.classList.toggle("hidden", !needsModule);
    if (!needsModule) return;
    const sdkReady = Boolean(dotnet && dotnet.meets_requirement);
    const installedProviders = state.providers.filter((p) => p.installed).length;
    txt.textContent = `Модули не установлены. .NET SDK 8.0+: ${sdkReady ? "готов" : "не найден"}. Доступно ИИ-провайдеров: ${installedProviders}.`;
    if (btnsBox) {
      btnsBox.innerHTML = "";
      for (const item of state.catalog.filter((c) => !c.installed)) {
        const btn = document.createElement("button");
        btn.className = "btn btn-primary";
        btn.textContent = `Скачать и установить ${item.name}`;
        btn.addEventListener("click", async () => {
          btn.disabled = true;
          btn.textContent = `Загрузка ${item.name}...`;
          try {
            const res = await callApi("install_module_from_catalog", item.id);
            if (res.ok) {
              applyModuleState(res);
              await refreshGamesAndDrafts();
              showToast(`Модуль ${res.id} v${res.version} установлен.`);
            } else {
              showToast(res.error || "Ошибка загрузки модуля", "error");
            }
          } finally {
            btn.disabled = false;
            btn.textContent = `Скачать и установить ${item.name}`;
          }
        });
        btnsBox.appendChild(btn);
      }
    }
  }

  function applyModuleState(res) {
    if (Array.isArray(res.modules)) state.modules = res.modules;
    if (Array.isArray(res.catalog)) state.catalog = res.catalog;
    if (res.compatibility) state.compatibility = res.compatibility;
    updateModulesBadge();
    renderModulesModal();
  }

  function renderCompatibilityBox() {
    const box = document.getElementById("compatibility-summary");
    if (!box) return;
    const comp = state.compatibility;
    if (!comp) {
      box.textContent = "Нажмите «Проверить» для диагностики модулей и окружения.";
      return;
    }
    const statusLabel = comp.ok ? "Совместимо" : "Есть замечания";
    const issueHtml = (comp.issues || []).length
      ? `<ul>${comp.issues.map((i) => `<li>${escapeHtml(i)}</li>`).join("")}</ul>`
      : "";
    box.innerHTML = `
      <div><strong>Статус:</strong> ${statusLabel} | Palimpsest v${escapeHtml(comp.hub_version)} | Python ${escapeHtml(comp.python_version)}</div>
      ${issueHtml}
    `;
  }

  function renderDefaultProviderSelect() {
    const sel = document.getElementById("default-provider-select");
    if (!sel) return;
    sel.innerHTML = `<option value="">Автоматически (первый найденный)</option>`;
    for (const p of state.providers) {
      const opt = document.createElement("option");
      opt.value = p.provider_id;
      opt.textContent = `${p.display_name} (${p.installed ? "установлен" : "не найден"})`;
      if (state.defaultProviderId === p.provider_id) {
        opt.selected = true;
      }
      sel.appendChild(opt);
    }
  }

  function renderModulesModal() {
    renderCompatibilityBox();
    renderDefaultProviderSelect();

    const catalogBox = document.getElementById("catalog-section");
    if (catalogBox) {
      catalogBox.innerHTML = "";
      const missingCatalog = state.catalog.filter((c) => !c.installed);
      if (missingCatalog.length) {
        for (const item of missingCatalog) {
          const card = document.createElement("div");
          card.className = "card";
          card.innerHTML = `
            <div class="card-title-row">
              <div class="card-title">${escapeHtml(item.name)} (<code>${escapeHtml(item.id)}</code>)</div>
              <span class="badge badge-info">Каталог GitHub</span>
            </div>
            <div class="muted small">${escapeHtml(item.description)}</div>
            <div class="row-end">
              <button class="btn btn-xs btn-primary" data-install-catalog="${escapeHtml(item.id)}">Установить с GitHub</button>
            </div>
          `;
          const btnInst = card.querySelector("[data-install-catalog]");
          btnInst.addEventListener("click", async () => {
            btnInst.disabled = true;
            btnInst.textContent = "Загрузка...";
            const res = await callApi("install_module_from_catalog", item.id);
            if (res.ok) {
              applyModuleState(res);
              await refreshGamesAndDrafts();
              renderModulesModal();
              showToast(`Модуль ${res.id} v${res.version} установлен.`);
            } else {
              btnInst.disabled = false;
              btnInst.textContent = "Установить с GitHub";
              showToast(res.error || "Не удалось скачать модуль", "error");
            }
          });
          catalogBox.appendChild(card);
        }
      }
    }

    const box = document.getElementById("modules-list");
    if (!box) return;
    box.innerHTML = "";
    if (!state.modules.length) {
      box.innerHTML = `<div class="warn-banner">Нет подключённых модулей. Установите модуль из каталога ниже, из ZIP/папки или подключите <code>dev-override</code>.</div>`;
      return;
    }
    for (const m of state.modules) {
      const card = document.createElement("div");
      card.className = "card";
      const srcBadge = m.source === "installed"
        ? `<span class="badge badge-ok">Релиз</span>`
        : `<span class="badge badge-info">${escapeHtml(m.source)}</span>`;
      const clearBtn = m.source === "dev_override"
        ? `<button class="btn btn-xs btn-secondary" data-clear-override="${escapeHtml(m.id)}">Сбросить dev-override</button>`
        : "";
      const upd = state.moduleUpdates[m.id];
      const updBadge = upd && upd.update_available
        ? `<span class="badge badge-warn">Доступна v${escapeHtml(upd.latest_version)}</span>`
        : "";
      const updBtn = upd && upd.update_available
        ? `<button class="btn btn-xs btn-primary" data-update-module="${escapeHtml(m.id)}">Обновить до v${escapeHtml(upd.latest_version)}</button>`
        : "";
      card.innerHTML = `
        <div class="card-title-row">
          <div class="card-title">${escapeHtml(m.name)} (<code>${escapeHtml(m.id)}</code>)</div>
          <div>${updBadge} ${srcBadge}</div>
        </div>
        <div class="muted small">Версия: ${escapeHtml(m.version)} | Контракт: ${escapeHtml(m.contractVersion)} | Движок: ${escapeHtml(m.engine)}</div>
        <div class="muted small"><code>${escapeHtml(m.module_root)}</code></div>
        ${(clearBtn || updBtn) ? `<div class="row-end">${updBtn} ${clearBtn}</div>` : ""}
      `;
      const btn = card.querySelector("[data-clear-override]");
      if (btn) {
        btn.addEventListener("click", async () => {
          const res = await callApi("clear_module_dev_override", m.id);
          if (res.ok) {
            applyModuleState(res);
            await refreshGamesAndDrafts();
            renderModulesModal();
            showToast(`dev-override для ${m.id} сброшен.`);
          } else {
            showToast(res.error || "Не удалось сбросить dev-override", "error");
          }
        });
      }
      const btnUpd = card.querySelector("[data-update-module]");
      if (btnUpd) {
        btnUpd.addEventListener("click", async () => {
          btnUpd.disabled = true;
          btnUpd.textContent = "Обновление...";
          const res = await callApi("update_module", m.id);
          if (res.ok) {
            delete state.moduleUpdates[m.id];
            applyModuleState(res);
            await refreshGamesAndDrafts();
            renderModulesModal();
            showToast(res.updated ? `Модуль ${m.id} обновлён до v${res.version}.` : `Установлена актуальная версия ${m.id}.`);
          } else {
            btnUpd.disabled = false;
            btnUpd.textContent = `Обновить до v${upd.latest_version}`;
            showToast(res.error || "Ошибка обновления модуля", "error");
          }
        });
      }
      box.appendChild(card);
    }
  }

  document.getElementById("btn-open-modules").addEventListener("click", () => {
    renderModulesModal();
    document.getElementById("modal-modules").classList.remove("hidden");
  });
  document.getElementById("btn-onboarding-open-modules")?.addEventListener("click", () => {
    renderModulesModal();
    document.getElementById("modal-modules").classList.remove("hidden");
  });
  document.getElementById("btn-check-compatibility")?.addEventListener("click", async () => {
    const btn = document.getElementById("btn-check-compatibility");
    btn.disabled = true;
    btn.textContent = "Проверка...";
    try {
      const res = await callApi("get_compatibility_report", true);
      if (res.ok) {
        state.compatibility = res.compatibility;
        updateDotnetBanner(res.dotnet);
        renderCompatibilityBox();
        showToast(res.compatibility?.ok ? "Система совместима." : "Обнаружены проблемы совместимости.", res.compatibility?.ok ? "ok" : "error");
      } else {
        showToast(res.error || "Ошибка проверки совместимости", "error");
      }
    } finally {
      btn.disabled = false;
      btn.textContent = "Проверить";
    }
  });
  document.getElementById("default-provider-select")?.addEventListener("change", async (e) => {
    const val = e.target.value || null;
    const res = await callApi("set_default_provider", val);
    if (res.ok) {
      state.defaultProviderId = res.default_provider_id || null;
      showToast(state.defaultProviderId ? `Провайдер по умолчанию: ${state.defaultProviderId}` : "Провайдер по умолчанию сброшен.");
    } else {
      e.target.value = state.defaultProviderId || "";
      showToast(res.error || "Не удалось сохранить провайдер", "error");
    }
  });
  document.getElementById("btn-close-modules").addEventListener("click", () => {
    document.getElementById("modal-modules").classList.add("hidden");
  });
  document.getElementById("btn-set-dev-override").addEventListener("click", async () => {
    const picked = await callApi("pick_folder", "Выберите локальную папку модуля (с palim-module.json)");
    if (!picked.ok) {
      showToast(picked.error || "Не удалось выбрать папку", "error");
      return;
    }
    if (!picked.path) return;
    const res = await callApi("set_module_dev_override", picked.path);
    if (res.ok) {
      applyModuleState(res);
      await refreshGamesAndDrafts();
      renderModulesModal();
      showToast(`Подключён dev-override: ${res.module?.id || picked.path}`);
    } else {
      showToast(res.error || "Ошибка подключения dev-override", "error");
    }
  });
  document.getElementById("btn-install-module-dir").addEventListener("click", async () => {
    const picked = await callApi("pick_folder", "Выберите распакованную папку релиза модуля");
    if (!picked.ok) {
      showToast(picked.error || "Не удалось выбрать папку", "error");
      return;
    }
    if (!picked.path) return;
    const res = await callApi("install_module_from_dir", picked.path);
    if (res.ok) {
      applyModuleState(res);
      await refreshGamesAndDrafts();
      renderModulesModal();
      const suffix = res.cleared_dev_override ? " (dev-override отключён)" : "";
      showToast(`Модуль ${res.id} v${res.version} установлен${suffix}.`);
    } else {
      showToast(res.error || "Ошибка установки модуля", "error");
    }
  });
  document.getElementById("btn-install-module-zip").addEventListener("click", async () => {
    const picked = await callApi("pick_module_archive");
    if (!picked.ok) {
      showToast(picked.error || "Не удалось выбрать архив", "error");
      return;
    }
    if (!picked.path) return;
    const res = await callApi("install_module_archive", picked.path);
    if (res.ok) {
      applyModuleState(res);
      await refreshGamesAndDrafts();
      renderModulesModal();
      const suffix = res.cleared_dev_override ? " (dev-override отключён)" : "";
      showToast(`Модуль ${res.id} v${res.version} установлен из архива${suffix}.`);
    } else {
      showToast(res.error || "Ошибка установки архива модуля", "error");
    }
  });
  document.getElementById("btn-check-module-updates").addEventListener("click", async () => {
    const btn = document.getElementById("btn-check-module-updates");
    btn.disabled = true;
    btn.textContent = "Проверка...";
    try {
      const res = await callApi("check_module_updates");
      if (!res.ok) {
        showToast(res.error || "Ошибка проверки обновлений", "error");
        return;
      }
      state.moduleUpdates = {};
      let availableCount = 0;
      for (const item of res.updates || []) {
        state.moduleUpdates[item.id] = item;
        if (item.update_available) availableCount += 1;
      }
      renderModulesModal();
      showToast(availableCount > 0 ? `Доступно обновлений: ${availableCount}` : "Все модули актуальны.");
    } finally {
      btn.disabled = false;
      btn.textContent = "Проверить обновления";
    }
  });

  window.addEventListener("pywebviewready", refreshGamesAndDrafts);
  if (window.__PALIM_TOKEN__ || (window.pywebview && window.pywebview.api)) {
    refreshGamesAndDrafts();
  }
})();
