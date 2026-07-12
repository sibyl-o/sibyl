/* DenseTable — searchable, sortable, paginated.
 * Usage: SibylWidgets.DenseTable.render(rootEl, {
 *   columns: [{ key, label, render?(row), num?:bool, sortKey?(row) }],
 *   rows: [...], pageSize: 25, search: true,
 * });
 */
(function () {
  "use strict";
  window.SibylWidgets = window.SibylWidgets || {};

  // HTML escape for the default-render path. Audit 2026-05-02 W2 CRITICAL:
  // raw `r[c.key]` interpolation into innerHTML was the XSS sink that, in
  // combination with CSP `unsafe-inline` and unsanitised stored fields
  // (audit-trail strategy/contract_id, worklist summary, lessons summary),
  // gave an attacker a stored-XSS chain that exfiltrates the operator's
  // localStorage API key. Columns that need raw HTML must opt in via an
  // explicit `render(row)` function.
  function escapeHtml(v) {
    if (v == null) return "";
    return String(v)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function render(root, opts) {
    if (!root) return;
    opts = opts || {};
    const columns = opts.columns || [];
    const all = opts.rows || [];
    const pageSize = opts.pageSize || 50;
    let page = 0;
    let sortKey = null;
    let sortDir = 0;       // 1 asc, -1 desc
    let query = "";

    root.innerHTML = `
      ${opts.search === false ? "" : `
      <div class="table-toolbar">
        <input type="search" placeholder="Search… (${all.length})" />
        <span class="muted" data-count></span>
        <span class="muted" data-paginator></span>
      </div>`}
      <table class="dense">
        <thead><tr></tr></thead>
        <tbody></tbody>
      </table>
    `;

    const headRow = root.querySelector("thead tr");
    columns.forEach((col, i) => {
      const th = document.createElement("th");
      // 2026-05-20 fix: honor explicit empty-string labels for cosmetic
      // columns (glyph col, action buttons, GitHub-link arrows). The
      // previous `col.label || col.key` fallback rendered the key
      // ("_glyph", "databaseId", "details", "actions") as the header
      // whenever label="" — six pages across the portal were silently
      // broken until this came up on /cicd. Falling through to `key`
      // still works when `label` is undefined.
      th.textContent = col.label != null ? col.label : col.key;
      if (col.num) th.classList.add("num");
      // A11Y-SORTTH-03 (revised): only columns with a non-empty label are
      // meaningfully sortable and should be keyboard tab stops.  Cosmetic /
      // action columns (label: "", e.g. _buttons, _actions, _glyph, _link,
      // _ci_glyph, _draft) must NOT get tabindex/role/aria-sort — they
      // would be dead tab stops with no affordance (WCAG 2.1.1 violation).
      // Heuristic endorsed by reviewer: sortable iff label is non-empty.
      const isSortable = (col.label || "").trim() !== "";
      // Shared sort action — used by both click and keydown handlers.
      function doSort() {
        if (sortKey === col.key) sortDir = sortDir === 1 ? -1 : 1;
        else { sortKey = col.key; sortDir = 1; }
        page = 0;
        renderRows();
      }
      th.addEventListener("click", doSort);
      if (isSortable) {
        // Keyboard-reachable: tabindex=0 + role=columnheader so Tab stops
        // on each header and Enter/Space fires the same sort as click.
        // aria-sort is kept in sync by renderRows() below.
        th.setAttribute("role", "columnheader");
        th.setAttribute("tabindex", "0");
        th.setAttribute("aria-sort", "none");
        // Enter or Space fires sort (WCAG 2.1 Success Criterion 2.1.1).
        th.addEventListener("keydown", (e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            doSort();
          }
        });
      }
      headRow.appendChild(th);
    });

    const search = root.querySelector("input[type=search]");
    if (search) {
      search.addEventListener("input", () => {
        query = search.value.toLowerCase();
        page = 0;
        renderRows();
      });
    }

    function filtered() {
      let xs = all;
      if (query) {
        xs = xs.filter(r => columns.some(c => {
          const v = r[c.key];
          return v != null && String(v).toLowerCase().includes(query);
        }));
      }
      if (sortKey) {
        const col = columns.find(c => c.key === sortKey);
        const fn = col && col.sortKey ? col.sortKey : (r => r[sortKey]);
        xs = xs.slice().sort((a, b) => {
          const av = fn(a), bv = fn(b);
          if (av == null && bv == null) return 0;
          if (av == null) return 1;
          if (bv == null) return -1;
          if (typeof av === "number" && typeof bv === "number") return (av - bv) * sortDir;
          return String(av).localeCompare(String(bv)) * sortDir;
        });
      }
      return xs;
    }

    function renderRows() {
      // Update sort indicators + aria-sort (A11Y-SORTTH-03).
      // Only touch aria-sort on sortable (labeled) columns — cosmetic columns
      // have no aria-sort attribute set and must not have one added here.
      headRow.querySelectorAll("th").forEach((th, i) => {
        th.classList.remove("sort-asc", "sort-desc");
        const col = columns[i];
        const colIsSortable = (col.label || "").trim() !== "";
        if (col.key === sortKey) {
          th.classList.add(sortDir === 1 ? "sort-asc" : "sort-desc");
          if (colIsSortable) {
            // aria-sort: "ascending" when sortDir=1, "descending" when sortDir=-1.
            th.setAttribute("aria-sort", sortDir === 1 ? "ascending" : "descending");
          }
        } else if (colIsSortable) {
          th.setAttribute("aria-sort", "none");
        }
      });
      const rows = filtered();
      const start = page * pageSize;
      const slice = rows.slice(start, start + pageSize);
      const tbody = root.querySelector("tbody");
      tbody.innerHTML = slice.map((r, i) => `
        <tr class="${i % 2 ? 'alt' : ''}">
          ${columns.map(c => {
            const cls = c.num ? "num" : "";
            // Custom render functions are trusted (defined statically in
            // page JS); the default branch escapes to block stored XSS.
            let v = c.render ? c.render(r) : escapeHtml(r[c.key]);
            // Node-returning render callbacks (the Pulse-migration cell
            // convention: el()/textContent construction) serialize via
            // outerHTML — interpolating a Node into this row template
            // otherwise stringifies to "[object HTMLSpanElement]" (and an
            // anchor to its href), which is what blanked every money cell
            // on paper-trading (2026-07-12). outerHTML of a textContent-
            // built node is escaped by construction. Per-node listeners do
            // NOT survive serialization — interactive cells must keep
            // using event delegation on the table root (they already do).
            if (v && typeof v === "object" && typeof v.outerHTML === "string") v = v.outerHTML;
            return `<td class="${cls}">${v}</td>`;
          }).join("")}
        </tr>
      `).join("");
      const counter = root.querySelector("[data-count]");
      if (counter) counter.textContent = `${rows.length}/${all.length}`;
      const pag = root.querySelector("[data-paginator]");
      if (pag) {
        const totalPages = Math.max(1, Math.ceil(rows.length / pageSize));
        pag.innerHTML = totalPages > 1
          ? `<button data-prev>‹</button> ${page + 1}/${totalPages} <button data-next>›</button>`
          : "";
        const prev = pag.querySelector("[data-prev]");
        const next = pag.querySelector("[data-next]");
        if (prev) prev.addEventListener("click", () => { page = Math.max(0, page - 1); renderRows(); });
        if (next) next.addEventListener("click", () => { page = Math.min(totalPages - 1, page + 1); renderRows(); });
      }
    }

    renderRows();

    return {
      update(rows) {
        opts.rows = rows;
        all.length = 0;
        Array.prototype.push.apply(all, rows);
        renderRows();
      }
    };
  }

  window.SibylWidgets.DenseTable = { render };
})();
