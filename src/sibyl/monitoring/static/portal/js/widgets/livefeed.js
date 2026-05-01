/* LiveFeed — NYSE-style horizontal scrolling tape of recent fills.
 *
 * Usage: SibylWidgets.LiveFeed.mount(rootEl, { maxItems: 30 });
 *   - subscribes to "fill_filled" events on App bus
 *   - bootstraps from /api/trades?limit=30
 */
(function () {
  "use strict";
  window.SibylWidgets = window.SibylWidgets || {};

  // Resolve App lazily inside mount(): widgets are loaded BEFORE portal.js
  // (see index.html script order), so capturing `window.SibylPortal` at
  // IIFE-eval time gives an empty placeholder. mount() runs after init,
  // so window.SibylPortal is fully populated by then.
  function mount(root, opts) {
    if (!root) return null;
    opts = opts || {};
    const App = window.SibylPortal;
    if (!App || typeof App.fetchJSON !== "function") {
      // Defensive: bail with a visible-but-degraded tape rather than
      // throwing, so App.pages.live can continue calling sibling boot fns.
      root.innerHTML = `<div class="trade-tape"><span class="tape-label">FILLS</span>
        <div class="tape-stream"><span class="muted">portal not ready</span></div></div>`;
      return null;
    }
    const maxItems = opts.maxItems || 30;
    root.innerHTML = `
      <div class="trade-tape">
        <span class="tape-label">FILLS</span>
        <div class="tape-stream"></div>
      </div>
    `;
    const stream = root.querySelector(".tape-stream");
    const items = [];

    // A trade row is "renderable" iff it has BOTH a recognizable
    // identifier AND a price. Without this filter the bootstrap from
    // /api/trades?limit=30 happily renders rows like {event:"order_sent"}
    // (no fill_price yet) or settlement audit rows missing ticker —
    // each becomes a meaningless `? @ —` placeholder tick. Multiplied
    // by 30 rows that's the "FILLS parade" the audit caught 2026-05-01.
    function isRenderable(t) {
      if (t == null || typeof t !== "object") return false;
      const hasId = !!(t.ticker || t.contract_id || t.symbol);
      const hasPrice =
        t.fill_price != null || t.price != null || t.price_cents != null;
      return hasId && hasPrice;
    }

    function fmtTick(t) {
      const side = (t.side || t.action || "").toUpperCase();
      const sideCls = side.startsWith("BUY") ? "pos" : (side.startsWith("SELL") ? "neg" : "muted");
      const ticker = t.ticker || t.contract_id || t.symbol;
      const price = t.fill_price != null ? t.fill_price : (t.price != null ? t.price : t.price_cents);
      const qty = t.fill_qty != null ? t.fill_qty : t.qty || t.quantity || "";
      const priceStr = (typeof price === "number" && price > 1)
        ? `$${(price > 100 ? price / 100 : price).toFixed(2)}`
        : (price != null ? price + "¢" : "—");
      return `
        <span class="tape-tick">
          <span class="ticker">${App.escapeHtml(ticker)}</span>
          <span class="${sideCls}">${App.escapeHtml(side)}</span>
          <span>${App.escapeHtml(qty)}</span>
          <span class="muted">@</span>
          <span>${priceStr}</span>
        </span>
      `;
    }

    function addItem(t, prepend) {
      if (!isRenderable(t)) return;  // drop placeholder-only rows
      if (prepend) items.unshift(t);
      else items.push(t);
      if (items.length > maxItems) items.length = maxItems;
      stream.innerHTML = items.map(fmtTick).join("");
      if (typeof App.flash === "function") App.flash(stream.firstElementChild);
    }

    // Bootstrap from /api/trades
    App.fetchJSON("/api/trades?limit=30").then(rows => {
      if (Array.isArray(rows)) {
        for (const r of rows.slice().reverse()) addItem(r, false);
      }
    }).catch(() => {});

    // Subscribe to fill events
    if (typeof App.on === "function") App.on("fill_filled", evt => addItem(evt, true));

    return { addItem };
  }

  window.SibylWidgets.LiveFeed = { mount };
})();
