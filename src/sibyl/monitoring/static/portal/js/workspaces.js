/* Sibyl Ops Portal — persistent named workspaces (Launchpad-lite).
 *
 * A workspace is a snapshot of the current portal state:
 *   - active page
 *   - sidebar collapsed flag
 *   - per-page filters (read from window.SibylPortal.state.filters)
 *   - per-widget chart time ranges (window.SibylPortal.state.timeRanges)
 *   - detached pop-out roster (registered by portal_popout.js)
 *
 * Storage is server-side under /api/portal/workspaces/<name>; the JSON
 * payload is opaque to the back-end. We POST when saving, GET when
 * switching. We mirror the most-recent list to localStorage so
 * Ctrl+1..9 hotkeys work even before the first GET completes.
 */
(function () {
  "use strict";

  const App = window.SibylPortal;
  if (!App) return; // portal.js failed to load — bail silently

  const LS_LAST_LIST = "sibyl-workspaces-last";

  const Workspaces = {
    state: {
      list: [],
      current: null, // active workspace name, if any
      saving: false,
    },

    /* ─────── Capture: read everything we want to persist ─────── */
    capture() {
      const state = {
        version: 1,
        active_page: App.state.page,
        sidebar_collapsed: document.body.classList.contains("sidebar-collapsed"),
        filters: Object.assign({}, App.state.filters || {}),
        time_ranges: Object.assign({}, App.state.timeRanges || {}),
        detached_widgets: this.detachedRoster(),
        captured_at: new Date().toISOString(),
      };
      return state;
    },

    detachedRoster() {
      // portal_popout.js maintains window.SibylPortal.state.detachedWidgets
      // as a {widget_id: {url, top, left, width, height}} map.
      const det = (App.state && App.state.detachedWidgets) || {};
      return Object.keys(det).map(k => ({ widget_id: k, ...det[k] }));
    },

    /* ─────── Apply: restore captured state into the running portal ─────── */
    async apply(state) {
      if (!state || typeof state !== "object") return;
      // 1. sidebar
      if (state.sidebar_collapsed === true) {
        document.body.classList.add("sidebar-collapsed");
      } else if (state.sidebar_collapsed === false) {
        document.body.classList.remove("sidebar-collapsed");
      }
      // 2. filters / time ranges — write before navigate so page boot uses them
      App.state.filters = Object.assign({}, state.filters || {});
      App.state.timeRanges = Object.assign({}, state.time_ranges || {});
      // 3. navigate to the captured page
      const page = state.active_page;
      if (page && page !== App.state.page && typeof App.navigate === "function") {
        await App.navigate(page);
      }
      // 4. re-open detached pop-outs (best effort — browser may block)
      const popout = window.SibylPopout;
      if (popout && Array.isArray(state.detached_widgets)) {
        for (const det of state.detached_widgets) {
          try {
            popout.open(det.widget_id, {
              top: det.top,
              left: det.left,
              width: det.width,
              height: det.height,
              fromWorkspace: true,
            });
          } catch (e) {
            console.debug("workspace: detach reopen failed:", e);
          }
        }
      }
    },

    /* ─────── Network ─────── */
    async fetchList() {
      try {
        const data = await App.fetchJSON("/api/portal/workspaces");
        const list = Array.isArray(data.workspaces) ? data.workspaces : [];
        this.state.list = list;
        try { localStorage.setItem(LS_LAST_LIST, JSON.stringify(list.map(w => w.name))); } catch (_) {}
        this.renderDropdown();
        return list;
      } catch (err) {
        console.warn("workspaces fetchList failed:", err);
        return [];
      }
    },

    async load(name) {
      if (!name) return null;
      try {
        const ws = await App.fetchJSON(`/api/portal/workspaces/${encodeURIComponent(name)}`);
        this.state.current = name;
        await this.apply(ws.state || ws);
        this.renderDropdown();
        return ws;
      } catch (err) {
        console.warn("workspaces load failed:", err);
        alert("Failed to load workspace: " + (err && err.message ? err.message : err));
        return null;
      }
    },

    async save(name) {
      if (!name) return null;
      if (this.state.saving) return null;
      this.state.saving = true;
      try {
        const state = this.capture();
        const url = `/api/portal/workspaces/${encodeURIComponent(name)}`;
        const res = await fetch(url, {
          method: "PUT",
          headers: App.apiHeaders(),
          body: JSON.stringify({ state }),
        });
        if (!res.ok) {
          let msg = `HTTP ${res.status}`;
          try { const j = await res.json(); msg = j.detail || j.error || msg; } catch (_) {}
          throw new Error(msg);
        }
        this.state.current = name;
        await this.fetchList();
        return await res.json();
      } catch (err) {
        console.warn("workspaces save failed:", err);
        alert("Failed to save workspace: " + (err && err.message ? err.message : err));
        return null;
      } finally {
        this.state.saving = false;
      }
    },

    async remove(name) {
      if (!name) return false;
      if (!confirm(`Delete workspace "${name}"?`)) return false;
      try {
        const res = await fetch(
          `/api/portal/workspaces/${encodeURIComponent(name)}`,
          { method: "DELETE", headers: App.apiHeaders() },
        );
        if (!res.ok) throw new Error("HTTP " + res.status);
        if (this.state.current === name) this.state.current = null;
        await this.fetchList();
        return true;
      } catch (err) {
        console.warn("workspaces delete failed:", err);
        alert("Failed to delete workspace: " + (err && err.message ? err.message : err));
        return false;
      }
    },

    /* ─────── UI: dropdown + manage modal ─────── */
    renderDropdown() {
      const dd = document.getElementById("workspace-dropdown-list");
      if (!dd) return;
      const list = this.state.list || [];
      const items = list.length
        ? list.map((w, i) => {
            const idx = i + 1;
            const hot = idx <= 9 ? `<span class="ws-hotkey">⌃${idx}</span>` : "";
            const active = w.name === this.state.current ? " active" : "";
            return `
              <div class="ws-item${active}" data-name="${App.escapeHtml(w.name)}">
                <span class="ws-name">${App.escapeHtml(w.name)}</span>
                ${hot}
              </div>`;
          }).join("")
        : `<div class="ws-empty">No workspaces saved</div>`;
      dd.innerHTML = `
        ${items}
        <div class="ws-sep"></div>
        <div class="ws-action" data-action="save-as">Save current as… <span class="ws-hotkey">⌃⇧S</span></div>
        <div class="ws-action" data-action="manage">Manage workspaces…</div>
      `;
      // Bind clicks
      dd.querySelectorAll(".ws-item").forEach(el => {
        el.addEventListener("click", e => {
          const n = el.dataset.name;
          this.closeDropdown();
          this.load(n);
        });
      });
      dd.querySelectorAll(".ws-action").forEach(el => {
        el.addEventListener("click", () => {
          const a = el.dataset.action;
          this.closeDropdown();
          if (a === "save-as") this.promptSaveAs();
          else if (a === "manage") this.openManageModal();
        });
      });
      // Update label
      const label = document.getElementById("workspace-dropdown-label");
      if (label) {
        label.textContent = this.state.current || "Workspace";
      }
    },

    promptSaveAs() {
      const name = prompt("Save current portal state as workspace name:", this.state.current || "");
      if (!name) return;
      const trimmed = name.trim();
      if (!trimmed || trimmed.length > 128) {
        alert("Name must be 1-128 chars.");
        return;
      }
      this.save(trimmed);
    },

    openManageModal() {
      const existing = document.getElementById("ws-manage-modal");
      if (existing) existing.remove();
      const list = this.state.list || [];
      const modal = document.createElement("div");
      modal.id = "ws-manage-modal";
      modal.className = "ws-modal-backdrop open";
      modal.innerHTML = `
        <div class="ws-modal">
          <div class="ws-modal-header">
            <span>Manage workspaces</span>
            <button id="ws-manage-close">×</button>
          </div>
          <div class="ws-modal-body">
            ${list.length === 0 ? `<div class="ws-empty">No workspaces saved.</div>` : ""}
            ${list.map((w, i) => {
              const idx = i + 1;
              const hot = idx <= 9 ? `Ctrl+${idx}` : "";
              return `
                <div class="ws-row" data-name="${App.escapeHtml(w.name)}">
                  <span class="ws-row-name">${App.escapeHtml(w.name)}</span>
                  <span class="ws-row-hotkey">${hot}</span>
                  <span class="ws-row-updated">${App.escapeHtml(w.updated_at || "")}</span>
                  <button class="ws-row-load">Load</button>
                  <button class="ws-row-rename">Rename</button>
                  <button class="ws-row-delete danger">Delete</button>
                </div>`;
            }).join("")}
          </div>
        </div>
      `;
      document.body.appendChild(modal);
      modal.addEventListener("click", e => {
        if (e.target === modal) modal.remove();
      });
      modal.querySelector("#ws-manage-close").addEventListener("click", () => modal.remove());
      modal.querySelectorAll(".ws-row").forEach(row => {
        const n = row.dataset.name;
        row.querySelector(".ws-row-load").addEventListener("click", async () => {
          modal.remove();
          await this.load(n);
        });
        row.querySelector(".ws-row-rename").addEventListener("click", async () => {
          const newName = prompt(`Rename "${n}" to:`, n);
          if (!newName || newName.trim() === n) return;
          // Rename = save-as new + delete old
          const ws = await App.fetchJSON(`/api/portal/workspaces/${encodeURIComponent(n)}`).catch(() => null);
          if (!ws) return;
          await fetch(`/api/portal/workspaces/${encodeURIComponent(newName.trim())}`, {
            method: "PUT",
            headers: App.apiHeaders(),
            body: JSON.stringify({ state: ws.state }),
          });
          await this.remove(n);
          modal.remove();
          this.openManageModal();
        });
        row.querySelector(".ws-row-delete").addEventListener("click", async () => {
          const ok = await this.remove(n);
          if (ok) {
            modal.remove();
            this.openManageModal();
          }
        });
      });
    },

    /* A11Y-ICONBTN-02: keep aria-expanded in sync at ALL three
     * menu-visibility change sites (toggle / close / outside-click).
     * The trigger button in index.html has aria-haspopup="menu" +
     * aria-expanded="false" as initial attributes; we only need to
     * keep the expanded state in sync here. */
    _syncAriaExpanded(open) {
      const trigger = document.getElementById("workspace-dropdown-trigger");
      if (trigger) trigger.setAttribute("aria-expanded", open ? "true" : "false");
    },

    toggleDropdown() {
      const dd = document.getElementById("workspace-dropdown-list");
      if (!dd) return;
      dd.classList.toggle("open");
      this._syncAriaExpanded(dd.classList.contains("open"));
    },
    closeDropdown() {
      const dd = document.getElementById("workspace-dropdown-list");
      if (dd) dd.classList.remove("open");
      this._syncAriaExpanded(false);
    },

    /* ─────── Keyboard shortcuts ─────── */
    initKeyboard() {
      document.addEventListener("keydown", e => {
        const tag = (e.target && e.target.tagName) || "";
        const editing = ["INPUT", "TEXTAREA", "SELECT"].includes(tag);

        // Ctrl+Shift+S — save current as new workspace
        if ((e.ctrlKey || e.metaKey) && e.shiftKey && e.key.toLowerCase() === "s") {
          e.preventDefault();
          this.promptSaveAs();
          return;
        }
        if (editing) return;

        // Ctrl+1..9 — switch to workspace by index
        if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey) {
          const k = e.key;
          if (k >= "1" && k <= "9") {
            const idx = parseInt(k, 10) - 1;
            const ws = (this.state.list || [])[idx];
            if (ws) {
              e.preventDefault();
              this.load(ws.name);
            }
          }
        }
      });
    },

    /* ─────── Entry point ─────── */
    init() {
      this.initKeyboard();
      // Wire dropdown trigger if present in DOM (topbar)
      const trigger = document.getElementById("workspace-dropdown-trigger");
      if (trigger) {
        trigger.addEventListener("click", e => {
          e.stopPropagation();
          this.toggleDropdown();
        });
        document.addEventListener("click", e => {
          const dd = document.getElementById("workspace-dropdown-list");
          if (!dd) return;
          // A11Y-ICONBTN-02: use closeDropdown() so aria-expanded stays in sync.
          if (!dd.contains(e.target) && !trigger.contains(e.target)) {
            this.closeDropdown();
          }
        });
      }
      this.fetchList();
    },
  };

  window.SibylWorkspaces = Workspaces;
  // Wait until the App init has run before binding
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => Workspaces.init());
  } else {
    // Defer to next tick so portal.js's DOMContentLoaded handler runs first
    setTimeout(() => Workspaces.init(), 0);
  }
})();
