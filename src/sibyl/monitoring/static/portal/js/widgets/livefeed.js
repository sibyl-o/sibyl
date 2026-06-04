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

    // Trade-log rows are shaped {timestamp, event, data:{...}} — the fill
    // fields (contract_id, price_cents, side, quantity) live under `data`, NOT
    // at top level, so the old top-level reads dropped every row and the tape
    // was permanently empty. Unwrap `data` and only render actual fills (the
    // log also carries signal/order/risk_breach/snapshot events). 2026-06-03.
    function fields(t) {
      const d = (t && typeof t.data === "object" && t.data) ? t.data : (t || {});
      return {
        event: t && t.event,
        ticker: d.ticker || d.contract_id || d.symbol,
        price: d.fill_price != null ? d.fill_price
          : (d.price_cents != null ? d.price_cents : d.price),
        side: d.side || d.action || "",
        qty: d.fill_qty != null ? d.fill_qty : (d.quantity != null ? d.quantity : d.qty),
      };
    }

    function isRenderable(t) {
      if (t == null || typeof t !== "object") return false;
      const f = fields(t);
      if (f.event && f.event !== "fill") return false;  // tape = fills only
      return !!f.ticker && f.price != null;
    }

    function fmtTick(t) {
      const f = fields(t);
      const side = String(f.side).toUpperCase();
      const sideCls = side.startsWith("BUY") || side === "YES" ? "pos"
        : (side.startsWith("SELL") || side === "NO" ? "neg" : "muted");
      const ticker = f.ticker;
      const price = f.price;
      const qty = f.qty != null ? f.qty : "";
      // price is in cents: 1-99 = a Kalshi contract (show "57¢"), >=100 = an
      // equity/option $-amount in cents (show "$125.00"). The old heuristic
      // rendered 57¢ as "$57.00".
      const priceStr = typeof price !== "number" ? (price != null ? String(price) : "—")
        : (price >= 100 ? `$${(price / 100).toFixed(2)}` : `${price}¢`);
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

    // Bootstrap from /api/trades — ?event=fill returns the last N FILLS even
    // when a book is halted and the recent log tail is all signal/order rows
    // (otherwise the 30 most-recent events are never fills → empty tape).
    App.fetchJSON("/api/trades?limit=" + maxItems + "&event=fill").then(rows => {
      if (Array.isArray(rows) && rows.length) {
        for (const r of rows.slice().reverse()) addItem(r, false);
      } else if (!items.length) {
        stream.innerHTML = `<span class="muted">no fills logged</span>`;
      }
    }).catch(() => {});

    // Subscribe to fill events
    if (typeof App.on === "function") App.on("fill_filled", evt => addItem(evt, true));

    return { addItem };
  }

  window.SibylWidgets.LiveFeed = { mount };
})();
