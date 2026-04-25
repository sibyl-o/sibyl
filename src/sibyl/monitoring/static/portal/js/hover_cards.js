/* Sibyl Ops Portal — Hover-cards (context popovers).
 *
 * Any element with a `data-hover-card="<type>:<id>"` attribute, when
 * hovered for ≥200 ms, produces a positioned popover with a small
 * type-specific summary. Server data is fetched via
 *
 *     GET /api/portal/hover-card?type=<type>&id=<id>
 *
 * Types:
 *   - strategy: { strategy, halted, day_pnl_usd, last_fill_at, sparkline:[..] }
 *   - model:    { model_id, status, rank_ic, last_retrain }
 *   - ticker:   { ticker, last_close, day_change_pct, sec_alerts_count }
 *
 * The popover disappears 200 ms after `mouseleave` on both the source
 * element and the card itself. Card responses are cached for 30 s.
 */
(function () {
  "use strict";

  if (!window.SibylPortal) return;
  const App = window.SibylPortal;

  const SHOW_DELAY_MS = 200;
  const HIDE_DELAY_MS = 200;
  const CACHE_TTL_MS = 30_000;

  const cache = new Map(); // key="type:id" -> { ts, data }

  let card = null;
  let showTimer = null;
  let hideTimer = null;
  let activeKey = null;

  function ensureCard() {
    if (card) return card;
    card = document.createElement("div");
    card.id = "sibyl-hover-card";
    card.className = "hover-card";
    card.setAttribute("role", "tooltip");
    document.body.appendChild(card);
    card.addEventListener("mouseenter", () => clearTimeout(hideTimer));
    card.addEventListener("mouseleave", scheduleHide);
    return card;
  }

  function scheduleHide() {
    clearTimeout(hideTimer);
    hideTimer = setTimeout(() => {
      if (card) card.classList.remove("visible");
      activeKey = null;
    }, HIDE_DELAY_MS);
  }

  function position(rect) {
    const c = ensureCard();
    const margin = 8;
    const cw = c.offsetWidth || 240;
    const ch = c.offsetHeight || 96;
    let x = rect.left + rect.width / 2 - cw / 2;
    let y = rect.bottom + margin;
    // Clamp into viewport.
    if (x < 4) x = 4;
    if (x + cw > window.innerWidth - 4) x = window.innerWidth - cw - 4;
    if (y + ch > window.innerHeight - 4) y = rect.top - ch - margin;
    c.style.left = `${Math.round(x)}px`;
    c.style.top = `${Math.round(y)}px`;
  }

  function fmt(val, kind) {
    if (val == null || (typeof val === "number" && isNaN(val))) return "—";
    if (kind === "usd")     return App.fmtUSD(val);
    if (kind === "pct")     return App.fmtPct(val);
    if (kind === "pctRaw")  return `${(val * 100).toFixed(2)}%`;
    return String(val);
  }

  function sparkSvg(values, w, h) {
    if (!Array.isArray(values) || values.length < 2) return "";
    const lo = Math.min(...values), hi = Math.max(...values);
    const span = hi - lo || 1;
    const stepX = w / (values.length - 1);
    const points = values.map((v, i) => {
      const x = (i * stepX).toFixed(1);
      const y = (h - ((v - lo) / span) * (h - 2) - 1).toFixed(1);
      return `${x},${y}`;
    }).join(" ");
    const last = values[values.length - 1];
    const first = values[0];
    const stroke = last >= first ? "var(--accent-green, #00d68f)" : "var(--accent-red, #ff3d71)";
    return `<svg class="hover-spark" viewBox="0 0 ${w} ${h}" width="${w}" height="${h}"
              preserveAspectRatio="none" aria-hidden="true">
              <polyline fill="none" stroke="${stroke}" stroke-width="1.2" points="${points}" />
            </svg>`;
  }

  function renderStrategy(d) {
    const halted = d.halted ? `<span class="hover-pill halted">HALTED</span>` :
                              `<span class="hover-pill armed">ARMED</span>`;
    const pnl = d.day_pnl_usd;
    const pnlClass = pnl == null ? "" : pnl >= 0 ? "pos" : "neg";
    return `
      <div class="hover-head">
        <span class="hover-title">${App.escapeHtml(d.strategy || "—")}</span>
        ${halted}
      </div>
      <div class="hover-rows">
        <div><span>Day P&amp;L</span><b class="${pnlClass}">${fmt(pnl, "usd")}</b></div>
        <div><span>Last fill</span><b>${App.escapeHtml(d.last_fill_at || "—")}</b></div>
        <div><span>Fills (30d)</span><b>${fmt(d.fills_30d)}</b></div>
      </div>
      ${sparkSvg(d.sparkline, 200, 28)}
    `;
  }

  function renderModel(d) {
    return `
      <div class="hover-head">
        <span class="hover-title">${App.escapeHtml(d.model_id || "—")}</span>
        <span class="hover-pill ${App.escapeHtml(d.status || "")}">${App.escapeHtml((d.status || "?").toUpperCase())}</span>
      </div>
      <div class="hover-rows">
        <div><span>Rank IC</span><b>${d.rank_ic != null ? d.rank_ic.toFixed(3) : "—"}</b></div>
        <div><span>IC IR</span><b>${d.ic_ir != null ? d.ic_ir.toFixed(3) : "—"}</b></div>
        <div><span>Last retrain</span><b>${App.escapeHtml(d.last_retrain || "—")}</b></div>
        <div><span>Domain</span><b>${App.escapeHtml(d.domain || "—")}</b></div>
      </div>
    `;
  }

  function renderTicker(d) {
    const chg = d.day_change_pct;
    const chgClass = chg == null ? "" : chg >= 0 ? "pos" : "neg";
    const alerts = d.sec_alerts_count || 0;
    const alertChip = alerts > 0
      ? `<span class="hover-pill warn">${alerts} SEC alert${alerts !== 1 ? "s" : ""}</span>`
      : `<span class="hover-pill muted">no alerts</span>`;
    return `
      <div class="hover-head">
        <span class="hover-title">${App.escapeHtml(d.ticker || "—")}</span>
        ${alertChip}
      </div>
      <div class="hover-rows">
        <div><span>Last close</span><b>${fmt(d.last_close, "usd")}</b></div>
        <div><span>Day Δ</span><b class="${chgClass}">${chg == null ? "—" : App.fmtPct(chg)}</b></div>
      </div>
    `;
  }

  function render(type, data) {
    const c = ensureCard();
    let body = "";
    if (data && data.error) {
      body = `<div class="hover-error">${App.escapeHtml(data.error)}</div>`;
    } else if (type === "strategy") body = renderStrategy(data || {});
    else if (type === "model")     body = renderModel(data || {});
    else if (type === "ticker")    body = renderTicker(data || {});
    else body = `<div class="hover-error">unknown type: ${App.escapeHtml(type)}</div>`;
    c.innerHTML = `<div class="hover-type">${App.escapeHtml(type)}</div>${body}`;
  }

  async function fetchCard(type, id) {
    const key = `${type}:${id}`;
    const now = Date.now();
    const hit = cache.get(key);
    if (hit && now - hit.ts < CACHE_TTL_MS) return hit.data;
    const url = `/api/portal/hover-card?type=${encodeURIComponent(type)}&id=${encodeURIComponent(id)}`;
    try {
      const data = await App.fetchJSON(url);
      cache.set(key, { ts: now, data });
      return data;
    } catch (err) {
      const data = { error: err.message || String(err) };
      cache.set(key, { ts: now, data });
      return data;
    }
  }

  function parseAttr(attr) {
    if (!attr) return null;
    const idx = attr.indexOf(":");
    if (idx <= 0) return null;
    return { type: attr.slice(0, idx).trim(), id: attr.slice(idx + 1).trim() };
  }

  /* ─────── Event delegation ─────── */

  document.addEventListener("mouseover", (e) => {
    const el = e.target.closest && e.target.closest("[data-hover-card]");
    if (!el) return;
    const parsed = parseAttr(el.getAttribute("data-hover-card"));
    if (!parsed) return;
    clearTimeout(showTimer);
    clearTimeout(hideTimer);
    const key = `${parsed.type}:${parsed.id}`;
    activeKey = key;
    showTimer = setTimeout(async () => {
      if (activeKey !== key) return;
      const data = await fetchCard(parsed.type, parsed.id);
      if (activeKey !== key) return; // pointer moved
      render(parsed.type, data);
      const c = ensureCard();
      c.classList.add("visible");
      const rect = el.getBoundingClientRect();
      // Two-pass position (need real width after render).
      requestAnimationFrame(() => position(rect));
    }, SHOW_DELAY_MS);
  });

  document.addEventListener("mouseout", (e) => {
    const el = e.target.closest && e.target.closest("[data-hover-card]");
    if (!el) return;
    clearTimeout(showTimer);
    scheduleHide();
  });

  // Hide on scroll/click anywhere.
  window.addEventListener("scroll", () => {
    if (card) card.classList.remove("visible");
    activeKey = null;
  }, true);
  document.addEventListener("click", () => {
    if (card) card.classList.remove("visible");
    activeKey = null;
  });

  // Expose for tests / manual use.
  App.hoverCards = {
    fetch: fetchCard,
    clearCache: () => cache.clear(),
  };
})();
