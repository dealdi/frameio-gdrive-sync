(() => {
  const state = {
    auth: null,
    // Frame.io navigation
    fioAccountId: "",
    fioWorkspaceId: "",
    fioProjectId: "",
    fioTrail: [], // [{ id, name, kind: 'folder' | 'version_stack' }]
    fioItems: [],
    fioNextAfter: null,
    // Google Drive navigation
    gdriveTrail: [{ id: "root", name: "My Drive" }],
    gdriveFolders: [],
    gdriveNextToken: null,
    gdriveSearch: "",
    // Selected files for transfer: Map<file_id, { account_id, file_id, file_name, file_size, media_type, view_url }>
    selectedFiles: new Map(),
    // Jobs Map<id, job>
    jobs: new Map(),
  };

  const $ = (id) => document.getElementById(id);

  // --- Helpers ---

  function formatBytes(bytes) {
    if (!bytes || bytes <= 0) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let idx = 0;
    let val = bytes;
    while (val >= 1024 && idx < units.length - 1) {
      val /= 1024;
      idx++;
    }
    return `${val.toFixed(val >= 100 || idx === 0 ? 0 : 1)} ${units[idx]}`;
  }

  function formatEta(remainingBytes, speedBps) {
    if (!speedBps || speedBps <= 0 || remainingBytes <= 0) return "";
    const secs = Math.ceil(remainingBytes / speedBps);
    if (secs < 60) return `${secs}s left`;
    const mins = Math.floor(secs / 60);
    const rem = secs % 60;
    if (mins < 60) return `${mins}m ${rem}s left`;
    const hrs = Math.floor(mins / 60);
    return `${hrs}h ${mins % 60}m left`;
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function toast(message, kind = "ok") {
    const area = $("toast-area");
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.innerHTML = `<span>${escapeHtml(message)}</span><button class="btn btn-sm btn-ghost">×</button>`;
    el.querySelector("button").onclick = () => el.remove();
    area.prepend(el);
    setTimeout(() => el.remove(), 7000);
  }

  async function api(url, opts = {}) {
    const resp = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
    const text = await resp.text();
    let data = {};
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      data = { detail: text };
    }
    if (!resp.ok) {
      throw new Error(data.detail || `Request failed (${resp.status})`);
    }
    return data;
  }

  // --- Auth & Setup ---

  async function loadAuthStatus() {
    try {
      const data = await api("/api/auth/status");
      state.auth = data;
      $("user-chip").textContent = data.user || "local-user";
      $("cb-frameio").textContent = data.callbacks.frameio;
      $("cb-google").textContent = data.callbacks.google;

      renderConn("frameio", data.frameio);
      renderConn("google", data.google);

      if (data.frameio.connected) {
        loadFioAccounts();
      } else {
        $("fio-list").innerHTML = `<div class="empty-state">${
          data.frameio.configured
            ? "Click Connect on Frame.io above to browse your projects."
            : "Add FRAMEIO_CLIENT_ID &amp; FRAMEIO_CLIENT_SECRET in .env first."
        }</div>`;
      }

      if (data.google.connected) {
        loadGdriveFolders("root", true);
      } else {
        $("gdrive-list").innerHTML = `<div class="empty-state">${
          data.google.configured
            ? "Click Connect on Google Drive above to browse your folders."
            : "Add GOOGLE_CLIENT_ID &amp; GOOGLE_CLIENT_SECRET in .env first."
        }</div>`;
      }

      updateActionBar();
    } catch (err) {
      toast(`Failed to load status: ${err.message}`, "err");
    }
  }

  function renderConn(provider, info) {
    const dot = $(`dot-${provider}`);
    const label = $(`label-${provider}`);
    const connectBtn = $(`btn-connect-${provider}`);
    const disconnectBtn = $(`btn-disconnect-${provider}`);

    dot.className = "dot";
    if (!info.configured) {
      dot.classList.add("warn");
      label.textContent = "Set .env keys";
      connectBtn.classList.add("hidden");
      disconnectBtn.classList.add("hidden");
    } else if (info.connected) {
      dot.classList.add("ok");
      label.textContent = info.account_label || "Connected";
      connectBtn.textContent = "Reconnect";
      connectBtn.classList.remove("hidden");
      disconnectBtn.classList.remove("hidden");
    } else {
      dot.classList.add("err");
      label.textContent = "Not connected";
      connectBtn.textContent = "Connect";
      connectBtn.classList.remove("hidden");
      disconnectBtn.classList.add("hidden");
    }
  }

  async function disconnectProvider(provider) {
    if (!confirm(`Disconnect ${provider === "frameio" ? "Frame.io" : "Google Drive"}?`)) return;
    await api(`/api/auth/${provider}/disconnect`, { method: "POST" });
    toast(`Disconnected ${provider}.`);
    await loadAuthStatus();
  }

  // --- Frame.io Browser ---

  async function loadFioAccounts() {
    const sel = $("select-account");
    sel.innerHTML = `<option value="">Loading accounts…</option>`;
    try {
      const { accounts } = await api("/api/frameio/accounts");
      sel.innerHTML = accounts.length
        ? accounts.map((a) => `<option value="${escapeHtml(a.id)}">${escapeHtml(a.display_name || a.name || a.id)}</option>`).join("")
        : `<option value="">No accounts found</option>`;
      if (accounts.length) {
        // Pick the first account that actually has workspaces or invited projects
        let pickedIdx = 0;
        let preloadedWorkspaces = null;
        for (let i = 0; i < accounts.length; i++) {
          try {
            const wsRes = await api(`/api/frameio/accounts/${encodeURIComponent(accounts[i].id)}/workspaces`);
            if (wsRes.workspaces && wsRes.workspaces.length > 0) {
              pickedIdx = i;
              preloadedWorkspaces = wsRes.workspaces;
              break;
            }
          } catch {
            // Try next account
          }
        }
        state.fioAccountId = accounts[pickedIdx].id;
        sel.value = state.fioAccountId;
        await loadFioWorkspaces(state.fioAccountId, preloadedWorkspaces);
      } else {
        $("fio-breadcrumbs").innerHTML = "";
        $("fio-list").innerHTML = `<div class="empty-state">No Frame.io v4 accounts found for this Adobe ID.</div>`;
      }
    } catch (err) {
      sel.innerHTML = `<option value="">Error loading</option>`;
      $("fio-list").innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
    }
  }

  async function loadFioWorkspaces(accountId, preloaded = null) {
    const sel = $("select-workspace");
    sel.innerHTML = `<option value="">Loading workspaces…</option>`;
    $("select-project").innerHTML = `<option value="">Project…</option>`;
    try {
      const workspaces =
        preloaded !== null
          ? preloaded
          : (await api(`/api/frameio/accounts/${encodeURIComponent(accountId)}/workspaces`)).workspaces;
      sel.innerHTML = workspaces.length
        ? workspaces.map((w) => `<option value="${escapeHtml(w.id)}">${escapeHtml(w.name || w.id)}</option>`).join("")
        : `<option value="">No workspaces</option>`;
      if (workspaces.length) {
        state.fioWorkspaceId = workspaces[0].id;
        sel.value = state.fioWorkspaceId;
        await loadFioProjects(accountId, state.fioWorkspaceId);
      } else {
        $("fio-breadcrumbs").innerHTML = "";
        $("fio-list").innerHTML = `<div class="empty-state">No workspaces or invited projects in this account. Try switching accounts in the dropdown above, or paste a Frame.io video URL.</div>`;
      }
    } catch (err) {
      sel.innerHTML = `<option value="">Error loading</option>`;
      $("fio-list").innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
    }
  }

  async function loadFioProjects(accountId, workspaceId) {
    const sel = $("select-project");
    sel.innerHTML = `<option value="">Loading projects…</option>`;
    try {
      const { projects } = await api(
        `/api/frameio/accounts/${encodeURIComponent(accountId)}/workspaces/${encodeURIComponent(workspaceId)}/projects`
      );
      sel.innerHTML = projects.length
        ? projects.map((p) => `<option value="${escapeHtml(p.id)}" data-root="${escapeHtml(p.root_folder_id || "")}">${escapeHtml(p.name || p.id)}</option>`).join("")
        : `<option value="">No projects</option>`;
      if (projects.length) {
        const first = projects[0];
        state.fioProjectId = first.id;
        sel.value = first.id;
        if (first.root_folder_id) {
          state.fioTrail = [{ id: first.root_folder_id, name: first.name || "Project Root", kind: "folder" }];
          await loadFioChildren(true);
        }
      } else {
        $("fio-breadcrumbs").innerHTML = "";
        $("fio-list").innerHTML = `<div class="empty-state">No projects in this workspace.</div>`;
      }
    } catch (err) {
      sel.innerHTML = `<option value="">Error loading</option>`;
      $("fio-list").innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
    }
  }

  async function loadFioChildren(reset = true) {
    const current = state.fioTrail[state.fioTrail.length - 1];
    if (!current || !state.fioAccountId) return;

    renderFioBreadcrumbs();
    if (reset) {
      state.fioItems = [];
      state.fioNextAfter = null;
      $("fio-list").innerHTML = `<div class="empty-state">Loading…</div>`;
    }

    const endpoint =
      current.kind === "version_stack"
        ? `/api/frameio/accounts/${encodeURIComponent(state.fioAccountId)}/version_stacks/${encodeURIComponent(current.id)}/children`
        : `/api/frameio/accounts/${encodeURIComponent(state.fioAccountId)}/folders/${encodeURIComponent(current.id)}/children`;

    const qs = state.fioNextAfter ? `?after=${encodeURIComponent(state.fioNextAfter)}` : "";
    try {
      const data = await api(endpoint + qs);
      state.fioItems = reset ? data.items : state.fioItems.concat(data.items);
      state.fioNextAfter = data.next_after || null;
      renderFioList();
    } catch (err) {
      $("fio-list").innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
    }
  }

  function renderFioBreadcrumbs() {
    const el = $("fio-breadcrumbs");
    el.innerHTML = state.fioTrail
      .map((node, idx) => {
        const active = idx === state.fioTrail.length - 1;
        const sep = idx > 0 ? `<span class="crumb-sep">/</span>` : "";
        return `${sep}<span class="crumb ${active ? "active" : ""}" data-idx="${idx}">${escapeHtml(node.name)}</span>`;
      })
      .join("");
    el.querySelectorAll(".crumb:not(.active)").forEach((c) => {
      c.onclick = () => {
        const idx = Number(c.dataset.idx);
        state.fioTrail = state.fioTrail.slice(0, idx + 1);
        loadFioChildren(true);
      };
    });
  }

  function renderFioList() {
    const box = $("fio-list");
    $("fio-more-wrap").classList.toggle("hidden", !state.fioNextAfter);

    if (!state.fioItems.length) {
      box.innerHTML = `<div class="empty-state">This folder is empty.</div>`;
      return;
    }

    // Sort folders & version stacks above files
    const sorted = [...state.fioItems].sort((a, b) => {
      const rank = (t) => (t === "folder" ? 0 : t === "version_stack" ? 1 : 2);
      return rank(a.type) - rank(b.type);
    });

    box.innerHTML = sorted
      .map((item) => {
        if (item.type === "folder" || item.type === "version_stack") {
          const icon = item.type === "folder" ? "📁" : "📚";
          const label = item.type === "folder" ? "Folder" : "Version Stack";
          return `
            <div class="item-row" data-kind="${escapeHtml(item.type)}" data-id="${escapeHtml(item.id)}" data-name="${escapeHtml(item.name)}">
              <div class="item-icon">${icon}</div>
              <div class="item-main">
                <div class="item-name">${escapeHtml(item.name)}</div>
                <div class="item-meta"><span>${label}</span></div>
              </div>
              <span class="muted">›</span>
            </div>`;
        }
        const checked = state.selectedFiles.has(item.id);
        const visual = item.thumbnail_url
          ? `<img class="item-thumb" src="${escapeHtml(item.thumbnail_url)}" alt="" loading="lazy" />`
          : `<div class="item-icon">🎬</div>`;
        return `
          <div class="item-row ${checked ? "selected" : ""}" data-kind="file" data-id="${escapeHtml(item.id)}">
            <input type="checkbox" class="item-check" ${checked ? "checked" : ""} />
            ${visual}
            <div class="item-main">
              <div class="item-name">${escapeHtml(item.name)}</div>
              <div class="item-meta">
                <span>${formatBytes(item.file_size)}</span>
                ${item.media_type ? `<span>${escapeHtml(item.media_type)}</span>` : ""}
              </div>
            </div>
          </div>`;
      })
      .join("");

    box.querySelectorAll(".item-row").forEach((row) => {
      const kind = row.dataset.kind;
      const id = row.dataset.id;
      if (kind === "folder" || kind === "version_stack") {
        row.onclick = () => {
          state.fioTrail.push({ id, name: row.dataset.name, kind });
          loadFioChildren(true);
        };
      } else {
        const item = state.fioItems.find((i) => i.id === id);
        row.onclick = (e) => {
          if (e.target.tagName !== "INPUT") {
            const cb = row.querySelector("input");
            cb.checked = !cb.checked;
          }
          toggleSelectFile(item, state.fioAccountId);
        };
      }
    });
  }

  function toggleSelectFile(item, accountId) {
    if (!item) return;
    if (state.selectedFiles.has(item.id)) {
      state.selectedFiles.delete(item.id);
    } else {
      state.selectedFiles.set(item.id, {
        account_id: accountId,
        file_id: item.id,
        file_name: item.name,
        file_size: item.file_size || 0,
        media_type: item.media_type || "",
        view_url: item.view_url || "",
      });
    }
    renderFioList();
    updateActionBar();
  }

  // --- Google Drive Browser ---

  function currentDestFolder() {
    return state.gdriveTrail[state.gdriveTrail.length - 1] || { id: "root", name: "My Drive" };
  }

  async function loadGdriveFolders(parentId, reset = true) {
    renderGdriveBreadcrumbs();
    const dest = currentDestFolder();
    $("dest-folder-label").textContent = state.gdriveTrail.map((n) => n.name).join(" / ");
    $("action-dest-name").textContent = dest.name;

    if (reset) {
      state.gdriveFolders = [];
      state.gdriveNextToken = null;
      $("gdrive-list").innerHTML = `<div class="empty-state">Loading folders…</div>`;
    }

    const params = new URLSearchParams();
    if (state.gdriveSearch) {
      params.set("q", state.gdriveSearch);
    } else {
      params.set("parent_id", parentId);
    }
    if (state.gdriveNextToken) {
      params.set("page_token", state.gdriveNextToken);
    }

    try {
      const data = await api(`/api/gdrive/folders?${params.toString()}`);
      state.gdriveFolders = reset ? data.folders : state.gdriveFolders.concat(data.folders);
      state.gdriveNextToken = data.next_page_token || null;
      renderGdriveList();
    } catch (err) {
      $("gdrive-list").innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
    }
  }

  function renderGdriveBreadcrumbs() {
    const el = $("gdrive-breadcrumbs");
    el.innerHTML = state.gdriveTrail
      .map((node, idx) => {
        const active = idx === state.gdriveTrail.length - 1;
        const sep = idx > 0 ? `<span class="crumb-sep">/</span>` : "";
        return `${sep}<span class="crumb ${active ? "active" : ""}" data-idx="${idx}">${escapeHtml(node.name)}</span>`;
      })
      .join("");
    el.querySelectorAll(".crumb:not(.active)").forEach((c) => {
      c.onclick = () => {
        const idx = Number(c.dataset.idx);
        state.gdriveSearch = "";
        $("input-gdrive-search").value = "";
        state.gdriveTrail = state.gdriveTrail.slice(0, idx + 1);
        loadGdriveFolders(currentDestFolder().id, true);
      };
    });
  }

  function renderGdriveList() {
    const box = $("gdrive-list");
    $("gdrive-more-wrap").classList.toggle("hidden", !state.gdriveNextToken);

    if (!state.gdriveFolders.length) {
      box.innerHTML = `<div class="empty-state">${
        state.gdriveSearch ? "No matching folders." : "No subfolders here. Transfers will upload directly into this folder."
      }</div>`;
      return;
    }

    box.innerHTML = state.gdriveFolders
      .map(
        (f) => `
      <div class="item-row" data-id="${escapeHtml(f.id)}" data-name="${escapeHtml(f.name)}">
        <div class="item-icon">📂</div>
        <div class="item-main">
          <div class="item-name">${escapeHtml(f.name)}</div>
        </div>
        <span class="muted">Open ›</span>
      </div>`
      )
      .join("");

    box.querySelectorAll(".item-row").forEach((row) => {
      row.onclick = () => {
        const id = row.dataset.id;
        const name = row.dataset.name;
        if (state.gdriveSearch) {
          state.gdriveSearch = "";
          $("input-gdrive-search").value = "";
          state.gdriveTrail = [{ id: "root", name: "My Drive" }, { id, name }];
        } else {
          state.gdriveTrail.push({ id, name });
        }
        loadGdriveFolders(id, true);
      };
    });
  }

  // --- Action Bar ---

  function updateActionBar() {
    const files = Array.from(state.selectedFiles.values());
    const count = files.length;
    const total = files.reduce((sum, f) => sum + (f.file_size || 0), 0);

    $("selected-count").textContent = `${count} video${count === 1 ? "" : "s"} selected`;
    $("selected-size").textContent = total > 0 ? `· ${formatBytes(total)}` : "";

    const chips = $("selected-chips");
    chips.innerHTML = files
      .map(
        (f) => `
      <span class="chip" title="${escapeHtml(f.file_name)}">
        <span>${escapeHtml(f.file_name)}</span>
        <button data-remove="${escapeHtml(f.file_id)}" aria-label="Remove">×</button>
      </span>`
      )
      .join("");
    chips.querySelectorAll("button").forEach((btn) => {
      btn.onclick = () => {
        state.selectedFiles.delete(btn.dataset.remove);
        renderFioList();
        updateActionBar();
      };
    });

    const ready =
      count > 0 &&
      state.auth &&
      state.auth.frameio.connected &&
      state.auth.google.connected;
    $("btn-start-transfer").disabled = !ready;
    $("btn-clear-selection").disabled = count === 0;
  }

  // --- Jobs & Live SSE ---

  async function loadJobs() {
    try {
      const { jobs } = await api("/api/jobs");
      state.jobs.clear();
      jobs.forEach((j) => state.jobs.set(j.id, j));
      renderJobs();
    } catch (err) {
      toast(`Failed to load jobs: ${err.message}`, "err");
    }
  }

  function renderJobs() {
    const list = $("queue-list");
    const jobs = Array.from(state.jobs.values()).sort((a, b) =>
      (b.created_at || "").localeCompare(a.created_at || "")
    );
    if (!jobs.length) {
      list.innerHTML = `<div class="empty-state">No transfers yet. Select a video above and click Start Transfer.</div>`;
      return;
    }

    list.innerHTML = jobs
      .map((j) => {
        const pct = j.total_bytes > 0 ? Math.min(100, (j.transferred_bytes / j.total_bytes) * 100) : j.status === "completed" ? 100 : 0;
        const renamed =
          j.final_file_name && j.final_file_name !== j.frameio_file_name
            ? `<span class="job-renamed">→ ${escapeHtml(j.final_file_name)}</span>`
            : "";
        const fillClass = j.status === "completed" ? "done" : j.status === "failed" ? "fail" : "";
        const speedStr = j.status === "running" && j.speed_bps > 0 ? `${formatBytes(j.speed_bps)}/s` : "";
        const etaStr = j.status === "running" ? formatEta(j.total_bytes - j.transferred_bytes, j.speed_bps) : "";

        const actions = [];
        if (j.status === "completed" && j.gdrive_web_view_link) {
          actions.push(
            `<a class="btn btn-sm btn-primary" href="${escapeHtml(j.gdrive_web_view_link)}" target="_blank" rel="noopener">Open in Drive ↗</a>`
          );
        }
        if (j.status === "queued" || j.status === "running") {
          actions.push(`<button class="btn btn-sm btn-danger" data-action="cancel" data-id="${escapeHtml(j.id)}">Cancel</button>`);
        }
        if (j.status === "failed" || j.status === "cancelled") {
          actions.push(`<button class="btn btn-sm btn-secondary" data-action="retry" data-id="${escapeHtml(j.id)}">Retry</button>`);
        }
        if (j.status !== "running") {
          actions.push(`<button class="btn btn-sm btn-ghost" data-action="delete" data-id="${escapeHtml(j.id)}" title="Remove from list">×</button>`);
        }

        return `
          <div class="job-card">
            <div class="job-top">
              <div class="job-title-wrap">
                <span class="status-pill status-${escapeHtml(j.status)}">${escapeHtml(j.status)}</span>
                <span class="job-name" title="${escapeHtml(j.frameio_file_name)}">${escapeHtml(j.frameio_file_name)}</span>
                ${renamed}
              </div>
              <div class="job-actions">${actions.join("")}</div>
            </div>
            <div class="progress-track">
              <div class="progress-fill ${fillClass}" style="width: ${pct.toFixed(1)}%"></div>
            </div>
            <div class="job-meta">
              <span>
                ${formatBytes(j.transferred_bytes)} / ${formatBytes(j.total_bytes)} (${pct.toFixed(1)}%)
                ${speedStr ? ` · ${speedStr}` : ""}
                ${etaStr ? ` · ${etaStr}` : ""}
              </span>
              <span>
                → ${escapeHtml(j.gdrive_folder_name || "My Drive")}
                ${j.triggered_by ? ` · by ${escapeHtml(j.triggered_by)}` : ""}
              </span>
            </div>
            ${j.error_message ? `<div class="job-error">${escapeHtml(j.error_message)}</div>` : ""}
          </div>`;
      })
      .join("");

    list.querySelectorAll("button[data-action]").forEach((btn) => {
      btn.onclick = async () => {
        const id = btn.dataset.id;
        const action = btn.dataset.action;
        try {
          if (action === "cancel") {
            await api(`/api/jobs/${id}/cancel`, { method: "POST" });
          } else if (action === "retry") {
            await api(`/api/jobs/${id}/retry`, { method: "POST" });
          } else if (action === "delete") {
            await api(`/api/jobs/${id}`, { method: "DELETE" });
            state.jobs.delete(id);
            renderJobs();
          }
        } catch (err) {
          toast(err.message, "err");
        }
      };
    });
  }

  function connectSSE() {
    const badge = $("sse-badge");
    const es = new EventSource("/api/events");
    es.addEventListener("connected", () => {
      badge.textContent = "● Live";
      badge.classList.remove("offline");
    });
    es.addEventListener("job_update", (ev) => {
      const job = JSON.parse(ev.data);
      state.jobs.set(job.id, job);
      renderJobs();
    });
    es.addEventListener("job_deleted", (ev) => {
      const { id } = JSON.parse(ev.data);
      state.jobs.delete(id);
      renderJobs();
    });
    es.onerror = () => {
      badge.textContent = "○ Reconnecting…";
      badge.classList.add("offline");
    };
  }

  // --- Event Listeners ---

  function bindEvents() {
    $("btn-toggle-setup").onclick = () => $("setup-drawer").classList.toggle("hidden");
    $("btn-disconnect-frameio").onclick = () => disconnectProvider("frameio");
    $("btn-disconnect-google").onclick = () => disconnectProvider("google");

    document.querySelectorAll("button[data-copy]").forEach((btn) => {
      btn.onclick = async () => {
        const text = $(btn.dataset.copy).textContent;
        try {
          await navigator.clipboard.writeText(text);
          toast(`Copied: ${text}`);
        } catch {
          toast("Select and copy manually.", "err");
        }
      };
    });

    // Frame.io selectors
    $("select-account").onchange = (e) => {
      state.fioAccountId = e.target.value;
      if (state.fioAccountId) loadFioWorkspaces(state.fioAccountId);
    };
    $("select-workspace").onchange = (e) => {
      state.fioWorkspaceId = e.target.value;
      if (state.fioAccountId && state.fioWorkspaceId) loadFioProjects(state.fioAccountId, state.fioWorkspaceId);
    };
    $("select-project").onchange = (e) => {
      const opt = e.target.selectedOptions[0];
      state.fioProjectId = e.target.value;
      const rootId = opt?.dataset?.root;
      if (rootId) {
        state.fioTrail = [{ id: rootId, name: opt.textContent, kind: "folder" }];
        loadFioChildren(true);
      }
    };
    $("btn-fio-refresh").onclick = () => {
      if (state.fioTrail.length) loadFioChildren(true);
      else loadFioAccounts();
    };
    $("btn-fio-more").onclick = () => loadFioChildren(false);

    // Paste Frame.io link
    $("form-fio-paste").onsubmit = async (e) => {
      e.preventDefault();
      const input = $("input-fio-url");
      const url = input.value.trim();
      if (!url) return;
      try {
        const res = await api("/api/frameio/resolve", {
          method: "POST",
          body: JSON.stringify({ url, account_id: state.fioAccountId || null }),
        });
        const f = res.file;
        state.selectedFiles.set(f.id, {
          account_id: res.account_id,
          file_id: f.id,
          file_name: f.name,
          file_size: f.file_size || 0,
          media_type: f.media_type || "",
          view_url: f.view_url || "",
        });
        input.value = "";
        updateActionBar();
        renderFioList();
        toast(`Added "${f.name}" (${formatBytes(f.file_size)}) to selection.`);
      } catch (err) {
        toast(err.message, "err");
      }
    };

    // Paste Google Drive folder link
    $("form-gdrive-paste").onsubmit = async (e) => {
      e.preventDefault();
      const input = $("input-gdrive-url");
      const url = input.value.trim();
      if (!url) return;
      try {
        const folder = await api("/api/gdrive/resolve", {
          method: "POST",
          body: JSON.stringify({ url }),
        });
        state.gdriveSearch = "";
        $("input-gdrive-search").value = "";
        state.gdriveTrail =
          folder.id === "root"
            ? [{ id: "root", name: "My Drive" }]
            : [{ id: "root", name: "My Drive" }, { id: folder.id, name: folder.name }];
        input.value = "";
        await loadGdriveFolders(folder.id, true);
        toast(`Target set to Google Drive folder "${folder.name}".`);
      } catch (err) {
        toast(err.message, "err");
      }
    };

    // Search Google Drive folders (debounced)
    let searchTimer = null;
    $("input-gdrive-search").oninput = (e) => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        state.gdriveSearch = e.target.value.trim();
        loadGdriveFolders(currentDestFolder().id, true);
      }, 300);
    };

    $("btn-gdrive-refresh").onclick = () => loadGdriveFolders(currentDestFolder().id, true);
    $("btn-gdrive-more").onclick = () => loadGdriveFolders(currentDestFolder().id, false);

    $("btn-gdrive-new-folder").onclick = async () => {
      const dest = currentDestFolder();
      const name = prompt(`Create new subfolder inside "${dest.name}":`);
      if (!name || !name.trim()) return;
      try {
        const created = await api("/api/gdrive/folders", {
          method: "POST",
          body: JSON.stringify({ parent_id: dest.id, name: name.trim() }),
        });
        state.gdriveTrail.push({ id: created.id, name: created.name });
        await loadGdriveFolders(created.id, true);
        toast(`Created folder "${created.name}".`);
      } catch (err) {
        toast(err.message, "err");
      }
    };

    // Transfer actions
    $("btn-clear-selection").onclick = () => {
      state.selectedFiles.clear();
      renderFioList();
      updateActionBar();
    };

    $("btn-start-transfer").onclick = async () => {
      const files = Array.from(state.selectedFiles.values());
      if (!files.length) return;
      const dest = currentDestFolder();
      const btn = $("btn-start-transfer");
      btn.disabled = true;
      try {
        const { jobs } = await api("/api/jobs", {
          method: "POST",
          body: JSON.stringify({
            files,
            gdrive_folder_id: dest.id,
            gdrive_folder_name: state.gdriveTrail.map((n) => n.name).join(" / "),
          }),
        });
        jobs.forEach((j) => state.jobs.set(j.id, j));
        state.selectedFiles.clear();
        renderFioList();
        updateActionBar();
        renderJobs();
        toast(`Queued ${jobs.length} transfer${jobs.length === 1 ? "" : "s"} → ${dest.name}`);
      } catch (err) {
        toast(err.message, "err");
        updateActionBar();
      }
    };
  }

  // Handle OAuth query params on return
  function checkUrlParams() {
    const params = new URLSearchParams(window.location.search);
    if (params.get("connected")) {
      const p = params.get("connected") === "frameio" ? "Frame.io" : "Google Drive";
      toast(`${p} connected successfully!`);
      window.history.replaceState({}, "", "/");
    } else if (params.get("auth_error")) {
      toast(`OAuth error: ${params.get("auth_error")}`, "err");
      window.history.replaceState({}, "", "/");
    }
  }

  // Init
  bindEvents();
  checkUrlParams();
  loadAuthStatus();
  loadJobs();
  connectSSE();
})();
