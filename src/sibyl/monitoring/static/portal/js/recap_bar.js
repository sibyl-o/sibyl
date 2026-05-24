/* Sibyl Ops Portal — Recap Bar.
 *
 * Single-row strip ABOVE the topbar showing the last operator/system action:
 *
 *   "Last action: HALT crypto_aggressive (latency: 87ms) — 3m ago"
 *
 * Updates by subscribing to /ws/live events:
 *   - kill_switch_change      → "HALT <strategy>" / "CLEAR <strategy>"
 *   - recommendation_decided  → "APPROVE <rec_id>" / "REJECT <rec_id>"
 *   - operator_override       → "<override_type>: <reason>"
 *
 * Latency is tracked between the operator-issued action (Cmd-K command,
 * page button click) and the WebSocket event echo. We expose a global
 * `SibylPortal.markActionStart(key)` so any actor can stamp a t0; the
 * WS handler resolves the matching key and computes elapsed ms.
 *
 * Persists the last 3 actions in localStorage under "sibyl-recap-bar"
 * so a refresh keeps the operator's context.
 */
(function () {
  "use strict";

  if (!window.SibylPortal) return;
  const App = window.SibylPortal;

  const LS_KEY = "sibyl-recap-bar";
  const MAX_RECAP = 3;

  function loadHistory() {
    try {
      const raw = localStorage.getItem(LS_KEY);
      if (!raw) return [];
      const arr = JSON.parse(raw);
      if (!Array.isArray(arr)) return [];
      return arr.slice(0, MAX_RECAP);
    } catch (_) { return []; }
  }

  function saveHistory(arr) {
    try {
      localStorage.setItem(LS_KEY, JSON.stringify(arr.slice(0, MAX_RECAP)));
    } catch (_) {}
  }

  function relTime(ts) {
    if (!ts) return "—";
    const now = Date.now();
    const t = typeof ts === "number" ? ts : Date.parse(ts);
    if (!t || isNaN(t)) return "—";
    const dt = Math.max(0, Math.floor((now - t) / 1000));
    if (dt < 5) return "just now";
    if (dt < 60) return `${dt}s ago`;
    if (dt < 3600) return `${Math.floor(dt / 60)}m ago`;
    if (dt < 86400) return `${Math.floor(dt / 3600)}h ago`;
    return `${Math.floor(dt / 86400)}d ago`;
  }

  function latencyClass(ms) {
    if (ms == null) return "";
    if (ms < 100) return "ok";
    if (ms < 500) return "warn";
    return "crit";
  }

  /* ─────── Action latency tracker ─────── */

  const pendingStarts = new Map(); // key → t0 (epoch ms)
  function markActionStart(key) {
    if (!key) return;
    pendingStarts.set(key, Date.now());
    // Auto-prune stale entries after 30 s.
    setTimeout(() => pendingStarts.delete(key), 30_000);
  }
  function popLatency(key) {
    if (!key || !pendingStarts.has(key)) return null;
    const t0 = pendingStarts.get(key);
    pendingStarts.delete(key);
    return Date.now() - t0;
  }

  /* ─────── DOM injection ─────── */

  function injectBar() {
    if (document.getElementById("sibyl-recap-bar")) return;
    const bar = document.createElement("div");
    bar.id = "sibyl-recap-bar";
    bar.className = "recap-bar";
    bar.innerHTML = `
      <span class="recap-label">LAST</span>
      <span class="recap-verb" id="recap-verb">—</span>
      <span class="recap-target" id="recap-target"></span>
      <span class="recap-lat" id="recap-lat"></span>
      <span class="recap-time" id="recap-time"></span>
      <span class="recap-spacer"></span>
      <span class="recap-history" id="recap-history"></span>
    `;
    const shell = document.querySelector(".app-shell");
    if (!shell) {
      document.body.insertBefore(bar, document.body.firstChild);
    } else {
      shell.parentNode.insertBefore(bar, shell);
      // Adjust grid so the topbar still fits.
      shell.classList.add("with-recap-bar");
    }
  }

  /* ─────── State + render ─────── */

  let state = {
    history: loadHistory(),
  };

  function render() {
    const last = state.history[0] || null;
    const verb = document.getElementById("recap-verb");
    const target = document.getElementById("recap-target");
    const lat = document.getElementById("recap-lat");
    const time = document.getElementById("recap-time");
    const hist = document.getElementById("recap-history");
    if (!verb) return;

    if (!last) {
      // Audit 2026-05-24 §1.10: an em-dash empty state made the recap
      // bar look frozen on every page. Use an explicit "(no actions
      // yet today)" so operators stop reading the dashboard as dead.
      verb.textContent = "(no actions yet today)";
      verb.className = "recap-verb verb-muted";
      target.textContent = "";
      lat.textContent = "";
      time.textContent = "";
      hist.textContent = "";
      return;
    }
    verb.textContent = last.verb;
    verb.className = "recap-verb verb-" + (last.verbClass || "info");
    target.textContent = last.target || "";
    if (last.latencyMs != null) {
      lat.textContent = `latency: ${last.latencyMs}ms`;
      lat.className = "recap-lat lat-" + latencyClass(last.latencyMs);
    } else {
      lat.textContent = "";
      lat.className = "recap-lat";
    }
    time.textContent = relTime(last.ts);

    const others = state.history.slice(1, MAX_RECAP);
    hist.innerHTML = others.map(a =>
      `<span class="recap-prev">${App.escapeHtml(a.verb)} ${App.escapeHtml(a.target || "")} · ${relTime(a.ts)}</span>`
    ).join("");
  }

  function pushAction(action) {
    state.history.unshift(action);
    state.history = state.history.slice(0, MAX_RECAP);
    saveHistory(state.history);
    render();
  }

  /* ─────── WS event mapping ─────── */

  function onWsEvent(evt) {
    if (!evt || !evt.event) return;
    let action = null;
    if (evt.event === "kill_switch_change") {
      const verb = evt.halted ? "HALT" : "CLEAR";
      const key = `kill_switch_change:${evt.strategy}:${evt.halted ? "halt" : "clear"}`;
      action = {
        verb,
        verbClass: evt.halted ? "halt" : "ok",
        target: evt.strategy || "",
        latencyMs: popLatency(key),
        ts: Date.now(),
      };
    } else if (evt.event === "recommendation_decided") {
      const verb = (evt.status || "decided").toUpperCase();
      const key = `recommendation_decided:${evt.request_id}`;
      action = {
        verb,
        verbClass: evt.status === "approved" ? "ok"
                  : evt.status === "rejected" ? "halt" : "info",
        target: evt.request_id || "",
        latencyMs: popLatency(key),
        ts: Date.now(),
      };
    } else if (evt.event === "operator_override") {
      const ot = evt.override_type || "override";
      action = {
        verb: ot.toUpperCase().slice(0, 24),
        verbClass: "info",
        target: (evt.reason || "").slice(0, 60),
        latencyMs: null,
        ts: Date.now(),
      };
    } else if (evt.event === "recommendation_pending") {
      action = {
        verb: "REC PENDING",
        verbClass: "info",
        target: evt.request_id || "",
        latencyMs: null,
        ts: Date.now(),
      };
    }
    if (action) pushAction(action);
  }

  /* ─────── Boot ─────── */

  function boot() {
    injectBar();
    render();
    setInterval(render, 30_000); // refresh relative timestamps
    if (typeof App.on === "function") {
      App.on("kill_switch_change", onWsEvent);
      App.on("recommendation_decided", onWsEvent);
      App.on("operator_override", onWsEvent);
      App.on("recommendation_pending", onWsEvent);
    }
    // Public API for action-start stamping.
    App.markActionStart = markActionStart;
    App.recapBar = {
      push: pushAction,
      markStart: markActionStart,
      render,
    };
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
