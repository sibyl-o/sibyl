/* Sibyl Ops Portal — top-level shell.
 *
 * Responsibilities:
 *   - SPA-ish hash-based routing across the sidebar pages (derived from
 *     index.html nav, which mirrors the server PAGES dict; deep links
 *     support "#<page>?<key>=<val>" sub-locators)
 *   - Fetch page fragment HTML from /pages/<name> and inject
 *   - Initialize per-page widgets after fragment is mounted
 *   - WebSocket /ws/live client with auto-reconnect (backoff + jitter)
 *   - Top-bar live stats (refreshed every 5s + on WS events)
 *   - Cmd-K command palette + keyboard shortcuts
 */
(function () {
  "use strict";

  // Routable pages — derived from the sidebar nav so index.html (which is
  // kept in lock-step with the server PAGES dict in portal_routes.py, and
  // guarded by scripts/check_portal_pages_drift.py) stays the single source
  // of truth. A hardcoded list here drifted to 11/20 pages once (audit
  // 2026-06-09 F#2) and silently killed deep links for the other nine.
  // This script tag sits after the sidebar markup, so the nav exists.
  const PAGES = Array.from(document.querySelectorAll(".nav-link[data-page]"))
    .map(a => a.dataset.page)
    .filter(Boolean);
  if (!PAGES.length) PAGES.push("live"); // catastrophic-DOM fallback only
  // NAV-03: PAGE_KEYS numeric glyphs must match the displayed number in index.html sidebar.
  // Festina dropped its numeric glyph (now uses ✦), so the number run is:
  //   1·Live  2·Strategies  3·Risk  4·Models  5·Markets  6·Audit  7·ChatOps
  //   8·Futures  9·Synthesis  =·CI/CD  0·Settings
  // (Futures bumped to 8; Synthesis to 9; cicd keeps its = symbol.)
  const PAGE_KEYS = { "1": "live", "2": "strategies", "3": "risk", "4": "models", "5": "markets",
                       "6": "audit", "7": "chatops", "8": "futures", "9": "synthesis", "0": "settings" };
  // NAV-02: g p t (paper-trading) and g r r (prs) were dead — no multi-key parser;
  // trailing key dropped → silently mis-navigated.  Reassigned to free single-key chords:
  //   g b → paper-trading   (b was unused)
  //   g q → prs             (q was unused)
  const G_PAGE_KEYS = { "y": "pulse", "o": "tomorrow", "e": "recommendations", "l": "live", "s": "strategies",
                         "r": "risk", "m": "models",
                         "k": "markets", "a": "audit", "c": "chatops", "x": "synthesis",
                         "d": "cicd", "u": "futures", "v": "risk-lens", "w": "positions", ",": "settings",
                         // audit 2026-06-09: nav advertises these chords but they were never mapped
                         "f": "festina", "t": "sports", "h": "alpha-health", "p": "paper-soak",
                         // NAV-02: paper-trading and prs reassigned to free single-key chords
                         "b": "paper-trading", "q": "prs",
                         // "g g" can never fire (a second g re-arms the prefix): Promotion
                         // moved to j; RSI (weather v3 → v1.1.1) takes n.
                         "j": "promotion", "n": "rsi" };
  // Review fix 2026-07-17: max age for _navBreakdownCache before the WS
  // topbar handler treats it as too stale to merge. 5 min = 5 missed 60s
  // polls — past that, persistent poll failure means the cached breakdown
  // is stale enough that the no-breakdown "—" guard beats guessing.
  const NAV_BREAKDOWN_TTL_MS = 300_000;

  const App = window.SibylPortal = {
    state: {
      page: "live",
      sub: null,            // active deep-link sub-locator ("ticket=1519")
      ws: null,
      wsConnected: false,
      wsBackoffMs: 1000,
      grafana: null,        // cached grafana embed map
      lastTopbarFetch: 0,
      eventListeners: {},   // event_type -> [handler, ...]
      gPrefix: false,       // g-prefix for jump shortcuts (vim-style)
    },

    /* ─────── Appearance: font-scale + density ─────── */

    /* TYPO-SCALE-02 + TYPO-DEADTOGGLE-03: apply persisted display prefs
     * as early as possible.  Called first inside init(), which runs on
     * DOMContentLoaded.  There is NO separate boot <script> in index.html —
     * adding one would require a nonce'd rewrite pass in portal_routes.py
     * (_stamp_csp_nonce / _read_index_html), which risks HTML drift on
     * hot-deploy.
     *
     * Tradeoff: because application happens on DOMContentLoaded (not before
     * first paint), a sub-frame flash is theoretically possible for non-default
     * settings when the browser renders the unstyled HTML first.  In practice
     * portal.js is not deferred, so it's render-blocking and the window is
     * negligible; operator-facing dashboard — the tradeoff is acceptable.
     *
     * Keys:
     *   localStorage['sibyl-font-scale'] — float 1.0–1.15 (clipped)
     *   localStorage['sibyl-density']    — 'comfortable' | 'compact'
     */
    applyAppearance() {
      const root = document.documentElement;

      // Font scale — clamp to [0.85, 1.15] to protect fixed-px row heights.
      const rawScale = parseFloat(localStorage.getItem("sibyl-font-scale") || "1");
      const scale = isNaN(rawScale) ? 1 : Math.max(0.85, Math.min(1.15, rawScale));
      root.style.setProperty("--font-scale", String(scale));

      // Density — comfortable (default) or compact.
      const density = localStorage.getItem("sibyl-density") || "comfortable";
      root.dataset.density = density === "compact" ? "compact" : "comfortable";
    },

    /* Persist + apply a font-scale value (1.0–1.15). */
    setFontScale(scale) {
      const clamped = Math.max(0.85, Math.min(1.15, parseFloat(scale) || 1));
      localStorage.setItem("sibyl-font-scale", String(clamped));
      document.documentElement.style.setProperty("--font-scale", String(clamped));
    },

    /* Persist + apply density ('comfortable' | 'compact'). */
    setDensity(value) {
      const v = value === "compact" ? "compact" : "comfortable";
      localStorage.setItem("sibyl-density", v);
      document.documentElement.dataset.density = v;
    },

    /* ─────── Initialization ─────── */
    init() {
      this.applyAppearance(); // apply persisted display prefs before rendering
      this.initNav();
      this.initKeyboard();
      this.initShortcutsOverlay(); // NAV-07: wire the `?` shortcut overlay
      this.initCmdK();
      this.connectWs();
      // W3-T3: track the last worklist signature received from the server push
      // so the topbar WS handler knows when to trigger a worklist refetch.
      this._lastWorklistSig = null;
      // Last full /api/portal/portfolio/nav payload (with breakdown) — the WS
      // topbar push carries only blended scalars and merges over this cache.
      this._navBreakdownCache = null;
      // Date.now() the cache was last refreshed — the WS handler only trusts
      // it within NAV_BREAKDOWN_TTL_MS (see below).
      this._navBreakdownCacheAt = null;
      this.refreshTopbar();
      // W3-T3 Poll→Push: topbar (NAV / day-P&L / halts / worklist) is now
      // pushed server-side every ~7s via {event:'topbar'} on /ws/live.
      // This interval is a 60s RECONCILING BACKSTOP only — it catches the rare
      // case where the WebSocket slow-consumer queue overflowed and dropped a
      // push. The bus can drop events for slow clients (portal_routes.py ~260).
      // Keep it gated on visibilityState so background tabs don't poll at all.
      // Out of scope (stay as-is): Live-page 30s health/recs polls, CI health
      // 30s poll, command palette lazy-load — those are separate Wave-3 tasks.
      setInterval(() => this.refreshTopbar(), 60_000);
      setInterval(() => this.tickClock(), 1000);
      // Phase L.30: poll CI health every 30s; updates the header dot.
      this.startCiHealthPoll();
      // NAV sparkline — 60s interval (separate from topbar scalar backstop so we
      // don't hammer the curve endpoint).
      this.startNavSparkPoll();
      this.tickClock();

      // Visibility gate: when the tab returns to the foreground, immediately
      // refresh the topbar and CI dot so the operator sees fresh data.
      // The interval callbacks themselves also short-circuit when hidden
      // (see refreshTopbar / _refreshCiHealth) — this catches the gap.
      // Mirror pattern: latency_audit.js visibilitychange handler (~:152).
      document.addEventListener("visibilitychange", () => {
        if (document.visibilityState === "visible") {
          this.refreshTopbar();
          this._refreshCiHealth();
          this._refreshNavSpark();
        }
      });

      // W3-T3: topbar push handler — server emits {event:'topbar', total_nav_cents,
      // day_pnl_cents, halt_count, worklist_sig} every ~7s when state changes.
      // This replaces per-tab 5s polling with one server-side compute cycle fanned
      // to all connected tabs. Latency: ≤7s for state changes, ≤60s for missed pushes.
      //
      // HALT cell safety (GLANCE-01): the push carries /halts/active's halt_count (null
      // when the server could not read the halts: the amber "?", INC) so
      // the halt cell stays responsive (~7s) for engine auto-trips even though the
      // reconciling backstop poll is now 60s. A missed push caught by the 60s
      // backstop retains the W2-T3 "⚠? on fetch failure" handling (never false
      // "all clear") via the existing refreshTopbar() error path.
      this.on("topbar", (evt) => {
        try {
          // Review fix 2026-07-17: the server push carries ONLY blended scalars
          // (_compute_topbar_snapshot: total_nav_cents / day_pnl_cents /
          // halt_count / worklist_sig — no breakdown, no day_pnl_source, no
          // paper_day_pnl_cents). Merge the fresh scalars over the full nav
          // payload cached by refreshTopbar so the split cells keep their
          // last-known values instead of being clobbered to "$0 sim · all
          // real" every ~7s. With no cache yet, renderTopbarMoney's
          // no-breakdown guard renders "—" split cells (unknown, never real).
          //
          // Review fix 2026-07-17: if 60s polling has been failing while the
          // WS stays alive, this cache can go arbitrarily stale. Only trust
          // it within NAV_BREAKDOWN_TTL_MS — past that, fall through to the
          // bare event (rendered "—" by the no-breakdown guard) rather than
          // merge fresh scalars onto a breakdown that may no longer reflect
          // reality.
          const cacheAge = this._navBreakdownCacheAt ? Date.now() - this._navBreakdownCacheAt : Infinity;
          const cached = (this._navBreakdownCache && cacheAge < NAV_BREAKDOWN_TTL_MS)
            ? this._navBreakdownCache
            : null;
          // Panel review 2026-07-17: only overwrite cached scalars with values
          // the push actually carries as finite numbers — a malformed push
          // must not clobber known-good totals with undefined/NaN.
          const merged = cached ? { ...cached } : null;
          if (merged) {
            if (Number.isFinite(evt.total_nav_cents)) merged.total_nav_cents = evt.total_nav_cents;
            if (Number.isFinite(evt.day_pnl_cents)) merged.day_pnl_cents = evt.day_pnl_cents;
          }
          this.renderTopbarMoney(merged || evt);
          // Halt cell (#2582 fold-1). The push carries /halts/active's own judgement:
          // halt_count an integer only when every book's halt state was read, null when
          // not (halts_known: the halts that were read; halt_unread_books: the books not
          // read). It is mapped through the poll's own topbarHaltArgs, and a push NEVER
          // paints the confirmed-empty "—": only the poll's measured answer may say "no
          // halts" (a push from an older server counted 0 over an unread set). A halt or
          // an unknown paints at once (an engine auto-trip shows in ~7 s). Absent: the
          // cell is left to the poll.
          if (evt.halt_count !== undefined) {
            const n = Number.isInteger(evt.halt_count) && evt.halt_count >= 0 ? evt.halt_count : null;
            const known = n !== null ? n : (Number.isInteger(evt.halts_known) && evt.halts_known > 0 ? evt.halts_known : 0);
            // renderTopbarHalt only reads .length, never the items.
            const [halts, unread] = this.topbarHaltArgs({
              halts: new Array(known).fill({}),
              available: n !== null,
              unread_books: evt.halt_unread_books,
            });
            if (halts === null || halts.length > 0) this.renderTopbarHalt(halts, unread);
          }
          // Worklist — refetch only when the server-side sig changes.
          // This keeps the ALERT/NEXT cells responsive to worklist mutations
          // without paying per-tab per-7s worklist query costs.
          const sig = typeof evt.worklist_sig === "string" ? evt.worklist_sig : null;
          if (sig !== null && sig !== this._lastWorklistSig) {
            this._lastWorklistSig = sig;
            // Refetch and re-render the worklist cells (ALERT+NEXT) via the
            // existing refreshTopbar() code path which already parses the
            // /api/portal/worklist response and calls renderTopbarItem.
            // We pass a lightweight flag so it skips the NAV/halt re-fetches
            // and only re-renders the worklist-derived cells.
            this._refreshWorklistCells();
          }
        } catch (e) {
          console.debug("topbar WS handler error:", e);
        }
      });

      // GLANCE-01: kill_switch_change WS event as an invalidation hint for the
      // HALT cell. Fires only for dashboard-initiated halts; engine auto-trips
      // arrive via the topbar push (~7s) above. Kept as defence-in-depth.
      this.on("kill_switch_change", () => { this.refreshTopbar(); });


      // Initial route from hash or default to live
      const initial = this.parseHash(location.hash);
      this.navigate(PAGES.includes(initial.page) ? initial.page : "live",
                    { replace: true, sub: initial.sub });
      window.addEventListener("hashchange", () => {
        const { page, sub } = this.parseHash(location.hash);
        if (!PAGES.includes(page)) return;
        if (page === this.state.page && sub === this.state.sub) return;
        this.navigate(page, { fromHash: true, sub });
      });
    },

    /* Parse "#<page>?<key>=<val>" (canonical deep-link form) into
     * {page, sub}. Tolerates the legacy "#<page>#<fragment>" form the
     * worklist used to emit — location.hash.replace("#", "") only strips
     * the FIRST '#', which made every page#fragment link a dead click
     * (audit 2026-06-09 F#1). sub is the raw locator ("ticket=1519" or
     * legacy "ticket-1519") or null. */
    parseHash(raw) {
      let s = String(raw || "");
      if (s.startsWith("#")) s = s.slice(1);
      let cut = s.length;
      for (const sep of ["?", "#"]) {
        const i = s.indexOf(sep);
        if (i !== -1 && i < cut) cut = i;
      }
      const page = s.slice(0, cut);
      const sub = cut < s.length ? s.slice(cut + 1) : null;
      return { page: page || "live", sub: sub || null };
    },

    /* ─────── Navigation ─────── */
    initNav() {
      document.querySelectorAll(".nav-link").forEach(a => {
        a.addEventListener("click", e => {
          e.preventDefault();
          const page = a.dataset.page;
          if (page) this.navigate(page);
        });
      });
    },

    // Wave 0 (spec §4 blast-radius): pages migrated to the Pulse design
    // system. Unmigrated pages get a muted "pre-pulse" chip beside their
    // title so mixed-era color semantics are self-identifying. Each wave
    // page PR adds its slug; the set (and chip) disappear at Wave 4 end.
    async navigate(page, opts) {
      opts = opts || {};
      // Capture the outgoing page BEFORE we overwrite state so teardown runs
      // on the page we are leaving, not the one we are navigating to.
      const prevPage = this.state.page;
      // Teardown hook: clear per-page timers/listeners registered during init.
      // Fully optional — pages without a teardown still navigate normally.
      if (prevPage && prevPage !== page) {
        try { if (App.pages[prevPage] && typeof App.pages[prevPage].teardown === "function") App.pages[prevPage].teardown(); } catch (e) { console.warn("teardown failed", prevPage, e); }
      }
      this.state.page = page;
      this.state.sub = opts.sub || null;
      // Update active style
      document.querySelectorAll(".nav-link").forEach(a => {
        a.classList.toggle("active", a.dataset.page === page);
      });
      const hashTarget = opts.sub ? `${page}?${opts.sub}` : page;
      if (!opts.fromHash && !opts.replace) location.hash = hashTarget;
      else if (opts.replace) history.replaceState(null, "", "#" + hashTarget);

      const root = document.getElementById("page-root");
      // Full-page skeleton (not a bare "Loading…" line): a slow page boot
      // (equities / tomorrow ~5-9s) now reads as "rendering" instead of a blank
      // screen. Generic dashboard shape (stat strip + widget blocks); the page
      // name stays visible so the operator knows what's loading. Replaced by the
      // page's own render on boot. escapeHtml inline keeps the innerHTML lint happy.
      root.innerHTML =
        `<div class="page-skeleton" role="status" aria-live="polite" aria-busy="true" aria-label="Loading ${this.escapeHtml(String(page))}">` +
          `<div class="sk-cap">Loading ${this.escapeHtml(String(page))}…</div>` +
          `<div class="sk-strip"><div class="skeleton sk-card"></div><div class="skeleton sk-card"></div>` +
            `<div class="skeleton sk-card"></div><div class="skeleton sk-card"></div><div class="skeleton sk-card"></div></div>` +
          `<div class="skeleton sk-block"></div>` +
          `<div class="sk-row"><div class="skeleton sk-block"></div><div class="skeleton sk-block"></div></div>` +
        `</div>`;
      try {
        const res = await fetch(`/pages/${page}`, { headers: this.authHeaders() });
        if (res.status === 401) {
          // No key set, or key rejected. Render inline paste-form so the
          // operator can authenticate without bouncing through Settings
          // (which is itself behind auth — chicken-and-egg).
          root.innerHTML = this.authPromptHTML();
          this.bindAuthPrompt();
          return;
        }
        if (!res.ok) {
          root.innerHTML = `<div class="page-error">Failed to load page: HTTP ${res.status}</div>`;
          return;
        }
        const html = await res.text();
        root.innerHTML = html;
        // innerHTML does not execute <script> nodes. Walk and re-inject
        // them so per-page initializers register their handlers on
        // App.pages before bootPage() fires.
        //
        // Audit 2026-05-02 C1: with CSP nonce in effect (script-src
        // 'nonce-…'; no 'unsafe-inline'), the recreated <script> needs
        // its nonce preserved or the browser refuses to execute it.
        // The trick: browsers nonce-hide — they move the attribute's
        // value to the `script.nonce` IDL property and read the
        // attribute back as empty. So we have to copy via the property
        // (orig.nonce), NOT via getAttribute('nonce').
        root.querySelectorAll("script").forEach(orig => {
          const s = document.createElement("script");
          for (const a of orig.attributes) {
            // Skip nonce — handled below via the IDL property.
            if (a.name === "nonce") continue;
            s.setAttribute(a.name, a.value);
          }
          if (orig.nonce) s.nonce = orig.nonce;
          s.text = orig.textContent;
          orig.parentNode.replaceChild(s, orig);
        });
        const PULSE_MIGRATED = new Set(["pulse", "live", "tomorrow", "risk", "promotion", "festina", "paper-trading", "positions", "futures", "strategies", "recommendations", "cicd", "prs", "chatops", "sports", "markets", "rsi"]);
        if (!PULSE_MIGRATED.has(page)) {
          const t = document.querySelector("#page-root .page-title");
          if (t && !t.querySelector(".pre-pulse-chip")) {
            const chip = document.createElement("span");
            chip.className = "pre-pulse-chip";
            chip.textContent = "pre-pulse";
            // aria-hidden: a visual-era marker only — keep it out of the
            // accessible heading name (screen readers shouldn't hear it).
            chip.setAttribute("aria-hidden", "true");
            chip.title = "This page has not been migrated to the Pulse design system yet — legacy color semantics apply.";
            t.appendChild(chip);
          }
        }
        this.bootPage(page, opts.sub || null);
        // A11Y-SKIPLINK-07: move focus to #page-root after each SPA route
        // change so keyboard users aren't stranded at their last focus
        // position inside the old page.  focus() works because #page-root
        // carries tabindex="-1" (set in index.html).  Skip if:
        //   (a) the current focus is already on an interactive element inside
        //       page-root (user is in the right place, e.g. from Cmd-K jump), OR
        //   (b) a sub-locator is present (deep link like "#audit?ticket=1519") —
        //       scrollToSub() owns the scroll destination; focusing page-root
        //       here would override the scrollIntoView() call in bootPage().
        const active = document.activeElement;
        const insidePage = root.contains(active) && active !== root;
        if (!insidePage && !opts.sub) {
          root.focus({ preventScroll: true });
        }
      } catch (err) {
        root.innerHTML = `<div class="page-error">Network error: ${App.escapeHtml(String(err))}</div>`;
      }
    },

    /* ─────── Page wiring — call out to per-page initializers ─────── */
    bootPage(page, sub) {
      // Each page fragment can declare a global initializer like
      //   window.SibylPortal.pages.live(root)
      // We tolerate missing initializers — pages with no JS still render
      // server-side HTML. `sub` is the deep-link sub-locator (e.g.
      // "ticket=1519" from "#audit?ticket=1519") or null.
      const fn = (App.pages || {})[page];
      if (typeof fn === "function") {
        try {
          fn(document.getElementById("page-root"), sub || null);
        } catch (err) {
          console.error("page init failed:", page, err);
        }
      }
      if (sub) this.scrollToSub(sub);
    },
    pages: {},
    // NAV-04: expose the DOM-derived page list so command_palette.js can derive
    // its index from the same single source of truth (index.html nav attrs).
    // Assigned after buildIndex on boot — see initCmdK() call in init().
    PAGES,

    /* Generic deep-link anchor: "ticket=1519" / legacy "ticket-1519" →
     * element id "ticket-1519". Page data loads async, so retry briefly;
     * pages whose initializer handles `sub` itself can simply not render
     * a matching id and this no-ops. */
    scrollToSub(sub) {
      const m = String(sub).match(/^([A-Za-z][\w-]*?)[=\-]([\w.:-]+)$/);
      if (!m) return;
      const id = `${m[1]}-${m[2]}`;
      let tries = 0;
      const attempt = () => {
        const el = document.getElementById(id);
        if (el) {
          el.scrollIntoView({ block: "center" });
          el.classList.add("sub-target-flash");
          setTimeout(() => el.classList.remove("sub-target-flash"), 2400);
          return;
        }
        if (++tries < 20) setTimeout(attempt, 250);
      };
      attempt();
    },

    /* ─────── Auth header — API-key from localStorage if present ─────── */
    /* The dashboard runs two auth layers: a legacy Bearer middleware
     * (rejects everything without `Authorization: Bearer <token>`) AND
     * the new RBAC `X-API-Key` header. We send the same token in both
     * so a single operator-pasted key satisfies both layers. */
    /* Mirror the localStorage api key into a cookie so the Grafana iframe's
     * WebSocket handshake (which can't set custom headers) authenticates.
     * Idempotent — set on every fetch is fine; cookies dedupe by name.
     * SameSite=Strict + Secure: portal is HTTPS-only behind Cloudflare Access. */
    _syncApiKeyCookie(key) {
      if (!key) return;
      try {
        // Only re-set if the cookie value differs from what we have, to
        // avoid spamming Set-Cookie noise in dev tools.
        const existing = (document.cookie.split(";")
          .map(c => c.trim())
          .find(c => c.startsWith("sibyl-api-key=")) || "")
          .slice("sibyl-api-key=".length);
        if (existing === encodeURIComponent(key)) return;
        // Phase L.13 visual-audit fix: ``Secure`` flag was unconditional
        // before, which makes browsers reject the cookie on http origins
        // (local dev, anyone hitting 127.0.0.1) and throw "Access is
        // denied for this document". Only set Secure when the page is
        // actually served over HTTPS so the cookie persists on http too.
        // try/catch belt-and-suspenders for opaque-origin documents
        // (about:blank, sandboxed iframes) where document.cookie throws.
        const secure = location.protocol === "https:" ? "; Secure" : "";
        document.cookie =
          "sibyl-api-key=" + encodeURIComponent(key) +
          "; path=/; SameSite=Strict" + secure;
      } catch (_) {
        /* opaque origin or sandbox — silent no-op */
      }
    },

    authHeaders() {
      const key = localStorage.getItem("sibyl-api-key") || "";
      this._syncApiKeyCookie(key);
      const h = { "Accept": "text/html, application/json" };
      if (key) {
        h["X-API-Key"] = key;
        h["Authorization"] = `Bearer ${key}`;
      }
      return h;
    },

    apiHeaders(extra) {
      const key = localStorage.getItem("sibyl-api-key") || "";
      this._syncApiKeyCookie(key);
      const h = Object.assign({ "Content-Type": "application/json" }, extra || {});
      if (key) {
        h["X-API-Key"] = key;
        h["Authorization"] = `Bearer ${key}`;
      }
      // Audit 2026-05-02 M1 — CSRF double-submit. Read the
      // sibyl-csrf cookie (set on every response by the server) and
      // echo it on every mutating request. SameSite=Strict guarantees
      // a cross-origin attacker can't read or set the cookie, so
      // matching cookie+header proves the request came from a tab the
      // operator actually opened.
      const csrf = (document.cookie.split(";")
        .map(c => c.trim())
        .find(c => c.startsWith("sibyl-csrf=")) || "")
        .slice("sibyl-csrf=".length);
      if (csrf) h["X-CSRF-Token"] = decodeURIComponent(csrf);
      return h;
    },

    /* URL-keyed coalescing cache (XC-PERF-02). Concurrent or near-duplicate
     * identical GETs within _FETCH_TTL_MS share ONE network round-trip, killing
     * the per-load duplicate fetches (chatops /actions /lessons, live /api/trading).
     * Each caller receives a CLONE, so a caller mutating its result cannot pollute
     * another caller's copy or the cached value (the un-cached path always returned
     * a fresh object). GET-only; failures are never cached; `opts.noCache` opts out. */
    _fetchCoalesce: {},
    _FETCH_TTL_MS: 3000,

    _cloneJSON(v) {
      if (v === null || typeof v !== "object") return v;
      try {
        return (typeof structuredClone === "function")
          ? structuredClone(v)
          : JSON.parse(JSON.stringify(v));
      } catch (_) {
        return JSON.parse(JSON.stringify(v));
      }
    },

    async fetchJSON(url, opts) {
      opts = opts || {};
      const method = (opts.method || "GET").toUpperCase();
      const cacheable = method === "GET" && !opts.noCache;

      if (cacheable) {
        const hit = this._fetchCoalesce[url];
        if (hit && (Date.now() - hit.ts) < this._FETCH_TTL_MS) {
          // In-flight or freshly-resolved: reuse the round-trip, hand back a clone.
          return this._cloneJSON(await hit.promise);
        }
      }

      opts.headers = this.apiHeaders(opts.headers);
      const promise = (async () => {
        const res = await fetch(url, opts);
        if (!res.ok) {
          let msg = `HTTP ${res.status}`;
          try { const j = await res.json(); msg = j.detail || j.error || msg; } catch (_) {}
          throw new Error(msg);
        }
        return await res.json();
      })();

      if (cacheable) {
        const entry = { ts: Date.now(), promise };
        this._fetchCoalesce[url] = entry;
        // Never cache a failure — evict at once so a transient blip isn't served.
        promise.catch(() => {
          if (this._fetchCoalesce[url] === entry) delete this._fetchCoalesce[url];
        });
        // Evict after the TTL so the next page-load re-fetches fresh data.
        promise.then(
          () => setTimeout(() => {
            if (this._fetchCoalesce[url] === entry) delete this._fetchCoalesce[url];
          }, this._FETCH_TTL_MS),
          () => {},
        );
        return this._cloneJSON(await promise);
      }

      return await promise;
    },

    /* ─────── Day P&L helper — replaces the unrealized-aggregate proxy ─────── */
    /* Day open is now computed server-side and shipped as the per-book
     * `day_open_equity_cents` scalar (/api/trading; see
     * _summarize_trading_pnl_history). The endpoint no longer ships the bulk
     * pnl_history, so we just sum (equity_now − day_open) here. A `null`
     * day_open means the server couldn't witness today's open (no history, or
     * >36h stale) → skip, exactly as the old client-side history-walk did. The
     * 04:00-UTC NY-midnight boundary + 36h-staleness logic moved to
     * ops_dashboard._day_open_equity_cents (a faithful port of this code). */
    computeDayPnlCents(rows) {
      if (!Array.isArray(rows)) return 0;
      let total = 0;
      for (const s of rows) {
        if (s.day_open_equity_cents == null) continue; // can't witness today → skip
        const nowEq = (s.equity_cents != null) ? s.equity_cents : 0;
        total += (nowEq - s.day_open_equity_cents);
      }
      return total;
    },

    /* ─────── Auth prompt — shown when /pages/<x> returns 401 ─────── */
    authPromptHTML() {
      return `
        <div class="page-section" style="max-width: 520px; margin: 64px auto; padding: 24px; border: 1px solid var(--border); border-radius: 4px; background: var(--panel);">
          <div style="font-size: 13px; font-weight: 600; margin-bottom: 6px;">Sibyl Ops Portal — authenticate</div>
          <div style="font-size: 11px; color: var(--muted); margin-bottom: 16px;">
            Paste your dashboard API key. The key is stored locally in your browser
            (<code>localStorage["sibyl-api-key"]</code>) and sent on every request.
            Get yours from <code>/etc/sibyl/env</code> on GMK
            (<code>SIBYL_DASHBOARD_ADMIN_KEY</code> or <code>_ANALYST_KEY</code>).
          </div>
          <input id="auth-prompt-input" type="password" autocomplete="off"
                 placeholder="Bearer token (64 hex chars)"
                 style="width: 100%; padding: 8px; background: var(--bg); color: var(--text); border: 1px solid var(--border); font-family: 'SF Mono', monospace; font-size: 11px; margin-bottom: 12px;" />
          <button id="auth-prompt-submit" style="background: var(--blue); color: white; border: 0; padding: 8px 16px; cursor: pointer; font-size: 12px; font-weight: 600;">
            Authenticate
          </button>
          <div id="auth-prompt-error" style="color: var(--red); font-size: 11px; margin-top: 12px; display: none;"></div>
        </div>
      `;
    },

    bindAuthPrompt() {
      const input = document.getElementById("auth-prompt-input");
      const btn = document.getElementById("auth-prompt-submit");
      const err = document.getElementById("auth-prompt-error");
      if (!input || !btn) return;
      input.focus();
      const submit = async () => {
        const key = (input.value || "").trim();
        if (!key) {
          err.textContent = "key required";
          err.style.display = "block";
          return;
        }
        // Probe the key by hitting an endpoint that requires auth
        try {
          const probe = await fetch("/api/status", {
            headers: { "X-API-Key": key, "Authorization": `Bearer ${key}` },
          });
          if (!probe.ok) {
            err.textContent = `key rejected: HTTP ${probe.status}`;
            err.style.display = "block";
            return;
          }
          localStorage.setItem("sibyl-api-key", key);
          // reconnect WS with the key + reload current page
          if (this.state.ws) try { this.state.ws.close(); } catch (_) {}
          this.connectWs();
          this.navigate(this.state.page, { replace: true });
        } catch (e) {
          err.textContent = `network: ${e}`;
          err.style.display = "block";
        }
      };
      btn.addEventListener("click", submit);
      input.addEventListener("keydown", e => { if (e.key === "Enter") submit(); });
    },

    /* ─────── WebSocket /ws/live ─────── */
    connectWs() {
      try {
        const proto = location.protocol === "https:" ? "wss:" : "ws:";
        // Audit 2026-05-02 H3: the API key used to be passed as
        // `?api_key=…` here so it could survive into Cloudflare Tunnel
        // access logs and browser history. Browsers cannot set custom
        // headers on the WebSocket constructor, but the upgrade
        // handshake DOES send cookies, so the SameSite=Strict
        // `sibyl-api-key` cookie (mirrored from localStorage by
        // _syncApiKeyCookie() above) is now what auths /ws/live.
        const key = localStorage.getItem("sibyl-api-key") || "";
        this._syncApiKeyCookie(key);
        const url = `${proto}//${location.host}/ws/live`;
        const ws = new WebSocket(url);
        this.state.ws = ws;

        ws.onopen = () => {
          this.state.wsConnected = true;
          this.state.wsBackoffMs = 1000;
          this.markWsState(true);
        };
        ws.onmessage = ev => {
          try {
            const evt = JSON.parse(ev.data);
            this.dispatchEvent(evt);
          } catch (_) {}
        };
        ws.onerror = () => { /* let onclose handle reconnect */ };
        ws.onclose = () => {
          this.state.wsConnected = false;
          this.markWsState(false);
          // Backoff with jitter: cap 30s
          const jitter = Math.random() * 500;
          const delay = Math.min(this.state.wsBackoffMs + jitter, 30000);
          this.state.wsBackoffMs = Math.min(this.state.wsBackoffMs * 2, 30000);
          setTimeout(() => this.connectWs(), delay);
        };
      } catch (err) {
        console.warn("ws connect failed:", err);
        setTimeout(() => this.connectWs(), 5000);
      }
    },

    markWsState(live) {
      const dot = document.getElementById("ws-dot");
      const txt = document.getElementById("ws-state");
      if (dot) {
        dot.classList.toggle("live", live);
        dot.classList.toggle("dead", !live);
      }
      // 2026-07-17 RC-1: this dot means the WEBSOCKET is up. It does not mean
      // live capital, live routing, or confirmed alpha. Do not call it "live".
      if (txt) txt.textContent = live ? "connected" : "offline";
    },

    /* ─────── Phase L.30 — global CI health dot in header ─────── */
    /* Refreshed every 30s by polling /api/portal/cicd. The dot styling
     * piggybacks on .conn-dot's live/dead classes (already in CSS) and
     * adds a 'warn' state for in-flight runs. */
    _ciState: { last: null, timer: null },

    /* C1 (#2514): the ONE reading of the server's "is main green?" verdict
     * (`ci_main` in /api/portal/cicd, computed from the newest completed CI and
     * Test push runs on main). The topbar dot and the /cicd hero both render
     * through this, so they cannot disagree on the state or its colour: `dot` is
     * the dot class of the hero's `cls` (the hero alone adds its fails, queue and
     * pool tints). A missing or unknown state reads UNKNOWN, never green; it keeps
     * the server's `as_of` (when the main build that is present last passed). */
    ciMainView(ci) {
      const state = ci && typeof ci.state === "string" ? ci.state : "unknown";
      const reason = (ci && ci.reason) || "no CI verdict in the payload";
      const at = (ci && ci.as_of) || null;
      if (state === "green") return { state: "GREEN", cls: "ok", dot: "live", label: "CI ✓", mark: "✓ green", reason, at };
      if (state === "red") return { state: "RED", cls: "fail", dot: "dead", label: "CI ✗", mark: "✗ red", reason, at };
      if (state === "running") return { state: "RUNNING", cls: "accruing", dot: "warn", label: "CI …", mark: "● running", reason, at };
      const unreadable = !!(ci && ci.list_error);
      return { state: "UNKNOWN", cls: unreadable ? "fail" : "mute", dot: unreadable ? "dead" : "", label: "CI ?", mark: "?", reason, at };
    },

    async _refreshCiHealth() {
      // Skip interval firings when hidden; visibilitychange handler calls us on return.
      if (document.visibilityState !== "visible") return;
      const dot = document.getElementById("ci-dot");
      const txt = document.getElementById("ci-state");
      if (!dot || !txt) return;
      try {
        const data = await this.fetchJSON("/api/portal/cicd");
        // The server's verdict, through the view the /cicd hero uses. Never
        // re-derive it from the run list here: the newest run on main is often
        // a scheduled job or a skipped dispatcher echo, not CI.
        const view = this.ciMainView(data && data.ci_main);
        dot.className = "conn-dot " + view.dot;
        txt.textContent = view.label;
        const cell = document.getElementById("topbar-ci-cell");
        if (cell) {
          let ago = "";
          if (view.at) {
            const sec = Math.max(1, Math.floor((Date.now() - new Date(view.at).getTime()) / 1000));
            ago = " · " + (sec < 60 ? `${sec}s` : sec < 3600 ? `${Math.floor(sec/60)}m`
                  : sec < 86400 ? `${Math.floor(sec/3600)}h` : `${Math.floor(sec/86400)}d`) + " ago";
          }
          cell.title = `${view.state}: ${view.reason}${ago} · click for /cicd`;
        }
      } catch (err) {
        // 401 / network failure. Per audit 2026-05-24 §1.11, the initial
        // `CI —` placeholder used to stick forever when the very first
        // poll failed — operator read "dashboard is frozen". Promote the
        // first failure to a visible `CI ?` so the badge communicates
        // "endpoint unreachable" rather than "no data yet". On subsequent
        // failures keep the previous good state intact so a transient
        // blip doesn't flap a healthy badge.
        if (txt.textContent === "CI —" || txt.textContent === "—" || !txt.textContent.trim()) {
          dot.className = "conn-dot";
          txt.textContent = "CI ?";
          const cell = document.getElementById("topbar-ci-cell");
          if (cell) cell.title = `CI endpoint unreachable: ${(err && err.message) || err}`;
        }
      }
    },

    startCiHealthPoll() {
      if (this._ciState.timer) return;  // idempotent
      // XC-POLISH-01: seed a distinct loading state so the cell reads "CI …"
      // (pulsing) before the first poll resolves, instead of the static "CI —"
      // placeholder that looks stuck on fast-painting pages.
      const dot = document.getElementById("ci-dot");
      const txt = document.getElementById("ci-state");
      if (dot && txt && (txt.textContent === "CI —" || txt.textContent === "—" || !txt.textContent.trim())) {
        dot.className = "conn-dot warn";
        txt.textContent = "CI …";
      }
      this._refreshCiHealth();
      this._ciState.timer = setInterval(() => this._refreshCiHealth(), 30_000);
    },

    /* ─────── NAV sparkline (7-day curve in topbar) ─────── */
    /* Separate 60s interval from the 5s scalar topbar poll so the full
     * curve fetch (window_h=168 = 7 days of hourly nav_cents) doesn't
     * hit the server 12× more than needed.  The scalar NAV number is
     * already updated by refreshTopbar(); this only draws the sparkline. */
    _navSparkTimer: null,

    async _refreshNavSpark() {
      if (document.visibilityState !== "visible") return;
      const svgEl = document.getElementById("topbar-nav-spark");
      if (!svgEl) return;
      if (!window.SibylWidgets || !window.SibylWidgets.Spark) return;
      try {
        const data = await this.fetchJSON("/api/portal/portfolio/nav?curve=true&window_h=168");
        const curve = (data && Array.isArray(data.curve)) ? data.curve : [];
        if (curve.length >= 2) {
          SibylWidgets.Spark.render(svgEl, {
            data: curve.map(p => p.nav_cents),
            color: "#4a9eff",
            width: 70,
            height: 18,
          });
        }
      } catch (_) {
        /* best-effort — topbar spark is decorative */
      }
    },

    startNavSparkPoll() {
      if (this._navSparkTimer) return;  // idempotent
      this._refreshNavSpark();
      this._navSparkTimer = setInterval(() => this._refreshNavSpark(), 60_000);
    },

    /* ─────── Event-bus ─────── */
    on(eventType, handler) {
      const list = this.state.eventListeners[eventType] || [];
      list.push(handler);
      this.state.eventListeners[eventType] = list;
    },

    // Mirror of App.on — removes the exact handler reference from the list.
    // No-op if the handler was never registered or already removed.
    // Called by per-page teardown() to prevent listener accumulation across visits.
    off(eventType, handler) {
      const list = this.state.eventListeners[eventType];
      if (!list) return;
      const idx = list.indexOf(handler);
      if (idx !== -1) list.splice(idx, 1);
    },

    dispatchEvent(evt) {
      const handlers = this.state.eventListeners[evt.event] || [];
      handlers.forEach(h => { try { h(evt); } catch (e) { console.error("handler err:", e); } });
      // Also dispatch to "*" listeners
      const all = this.state.eventListeners["*"] || [];
      all.forEach(h => { try { h(evt); } catch (e) { console.error("handler err:", e); } });
    },

    /* 2026-07-17 review RC-2: the topbar is in the app shell, so whatever it
     * renders appears on all 23 pages. It used to render ONE blended
     * total_nav_cents while the payload already carried the split — which
     * defeated Pulse's "split, never blended" band 18px below it.
     * paper_day_pnl_cents / day_pnl_source come from the nav route unchanged;
     * this only stops discarding them. Realness of the live_* buckets is now
     * ledger-derived (Task 6, 2026-07-17): nav.py splits paper: /
     * broker-paper: / live: so live_cash_cents/live_value_cents mean real
     * capital only — broker-paper: (a real broker connection holding
     * simulated money) folds into its own tier instead. */
    renderTopbarMoney(navData) {
      if (!navData) return;
      const navEl = document.getElementById("topbar-nav");
      const simEl = document.getElementById("topbar-nav-sim");
      const realEl = document.getElementById("topbar-nav-real");
      const total = navData.total_nav_cents;
      // Panel review 2026-07-17: money guards use Number.isFinite, not
      // typeof — `typeof NaN === "number"` passes, and every NaN comparison
      // is false, so a malformed payload could render "$NaN" on all 23 pages
      // AND slip the incoherent-split guard below.
      if (navEl && Number.isFinite(total)) {
        if (this.flashIfChanged) this.flashIfChanged(navEl, total);
        navEl.textContent = this.fmtUSD(total / 100);
      }
      // Set below when the breakdown branch finds sim/real don't add up to
      // total (stale cache / topology change) — suppresses the day-P&L note
      // too, since that note also implies a trustworthy split.
      let splitIncoherent = false;
      // Review fix 2026-07-17: no breakdown ⇒ no split claim. The WS topbar
      // push and the /api/trading fallback carry ONLY blended scalars; treating
      // an absent breakdown as {} computed sim=0 / real=total and labeled the
      // fully blended NAV as 100% real. Unknown realness renders as unknown
      // ("—"), never as real. The blended headline total still renders above.
      if (!navData.breakdown) {
        if (simEl) simEl.textContent = "—";
        if (realEl) realEl.textContent = "—";
      } else {
        const b = navData.breakdown;
        const sum = (o) => Object.values(o || {}).reduce((a, v) => a + (v || 0), 0);
        // broker_paper_* are populated by the ledger realness tier (Task 6,
        // 2026-07-17): breakdown.broker_paper_cash/broker_paper_value are
        // real broker connections holding SIMULATED money (e.g. Alpaca
        // paper), so they belong in sim, not real — nav.py folds them out of
        // live_cash_cents/live_value_cents for exactly this reason.
        const simCents = sum(b.paper) + sum(b.broker_paper_cash) + sum(b.broker_paper_value);
        const realCents = (Number.isFinite(total) && Number.isFinite(simCents))
          ? total - simCents
          : null;
        // Incoherent split (stale cache / topology change / non-finite
        // arithmetic) renders unknown, never a negative "real" and never NaN.
        splitIncoherent = !Number.isFinite(total) || !Number.isFinite(simCents)
          || realCents < 0 || simCents > total;
        if (splitIncoherent) {
          if (simEl) simEl.textContent = "—";
          if (realEl) realEl.textContent = "—";
        } else {
          if (simEl) simEl.textContent = this.fmtUSD(simCents / 100);
          if (realEl && realCents !== null) realEl.textContent = this.fmtUSD(realCents / 100);
        }
      }

      const pnlEl = document.getElementById("topbar-day-pnl");
      const noteEl = document.getElementById("topbar-day-pnl-note");
      const dayPnl = navData.day_pnl_cents;
      if (pnlEl && Number.isFinite(dayPnl)) {
        if (this.flashIfChanged) this.flashIfChanged(pnlEl, dayPnl);
        pnlEl.textContent = this.fmtUSDDelta(dayPnl / 100);
        pnlEl.classList.toggle("pos", dayPnl > 0);
        pnlEl.classList.toggle("neg", dayPnl < 0);
        if (this.applyPnLClass) this.applyPnLClass(pnlEl, dayPnl / 100);
      }
      // An unqualified Day P&L implies attributable performance. When the
      // route says it summed everything, say so rather than imply skill.
      // No-breakdown payloads clear the note too — no split claims at all.
      if (noteEl) {
        const paperPnl = navData.paper_day_pnl_cents;
        noteEl.textContent = (!splitIncoherent && navData.breakdown && navData.day_pnl_source === "total" && Number.isFinite(paperPnl))
          ? "incl. " + this.fmtUSDDelta(paperPnl / 100) + " sim"
          : "";
      }
    },

    /* ─────── Top-bar refresh ─────── */
    async refreshTopbar() {
      // Skip interval firings when the tab is hidden; the visibilitychange
      // listener in init() will call us immediately when the tab returns.
      // The initial direct call (init() line above) always runs while visible.
      if (document.visibilityState !== "visible") return;
      const t0 = (typeof performance !== "undefined" && performance.now)
        ? performance.now() : Date.now();
      try {
        // ALERT + NEXT replace HALTS + RECS counters as of WS-3a. The
        // worklist endpoint already aggregates the five operator-relevant
        // surfaces (halts, recommendations, anomalies, cohorts, service
        // failures) and sorts severity-desc + ts-desc — items[0] is the
        // top-of-mind finding. NAV + Day P&L unchanged.
        // NAV is now the WHOLE book — paper equity + live-broker cash + marked
        // live positions — from /api/portal/portfolio/nav (the ledger the topbar
        // used to ignore). Fall back to paper-only /api/trading if it's down so
        // the headline degrades rather than blanks.
        // GLANCE-01: fold halts/active into the existing 5s topbar poll so the
        // HALT cell is always driven by polling, not WS-only. Engine auto-trips
        // (VPIN/drawdown/reconciliation) fire in other processes and never reach
        // the dashboard's in-process WS bus. kill_switch_change WS event is wired
        // only as an invalidation hint below (see dispatchEvent handling in init).
        const [navData, worklist, haltsData] = await Promise.all([
          this.fetchJSON("/api/portal/portfolio/nav?curve=false").catch(() => null),
          this.fetchJSON("/api/portal/worklist").catch(() => ({ items: [] })),
          this.fetchJSON("/api/portal/halts/active").catch(() => null),
        ]);
        let nav = 0;
        let dayPnl = 0;
        if (navData && navData.total_nav_cents != null) {
          nav = navData.total_nav_cents;
          dayPnl = navData.day_pnl_cents || 0;
        } else {
          const trading = await this.fetchJSON("/api/trading").catch(() => []);
          if (Array.isArray(trading)) {
            for (const s of trading) nav += s.equity_cents || 0;
          }
          dayPnl = this.computeDayPnlCents(Array.isArray(trading) ? trading : []);
        }
        const items = Array.isArray(worklist.items) ? worklist.items : [];

        // Cache the full nav payload (WITH breakdown) so the WS topbar push —
        // which carries only blended scalars — can merge fresh totals over the
        // last-known split fields instead of clobbering the split cells.
        if (navData && navData.breakdown) {
          this._navBreakdownCache = navData;
          this._navBreakdownCacheAt = Date.now();
        }
        // The /api/trading fallback object has no breakdown, so the
        // no-breakdown guard in renderTopbarMoney renders "— sim · — real".
        this.renderTopbarMoney(navData || { total_nav_cents: nav, day_pnl_cents: dayPnl });

        // ALERT — top item by severity (any kind). Informational; surfaces
        // anomalies/cohorts that ALERT-only is sufficient to flag.
        const alertItem = items[0] || null;
        this.renderTopbarItem("alert", alertItem);

        // NEXT — top actionable item (verb in approve/clear/restart/backfill).
        // Falls back to the next-highest severity item if no actionable one
        // is found, so the cell is rarely empty when work exists.
        const ACTIONABLE = new Set(["approve", "clear", "restart", "backfill"]);
        const nextItem = items.find(i => ACTIONABLE.has(i.action))
          || items[1]
          || alertItem;
        this.renderTopbarItem("next", nextItem);

        // HALT cell (GLANCE-01) — dedicated kill-switch status.
        // Red+solid chip when any halt is active; muted+icon-only at 0.
        // null = fetch failed or the route could not read the halts (unknown state, INC:
        // its error body is never "confirmed empty"); [] = confirmed empty; [..] = halted.
        // Poll is the authoritative driver, and the only one that may paint "no halts":
        // the WS push paints a halt or an unknown, never the empty cell (#2582 fold-1).
        this.renderTopbarHalt(...this.topbarHaltArgs(haltsData));
      } catch (err) {
        // Fail soft — topbar shouldn't error-page the whole shell.
        // Defensively mark the halt cell unknown so a sync throw before the
        // halt render doesn't leave a misleading "no halts" state.
        try { this.renderTopbarHalt(null); } catch (_) {}
        console.debug("topbar refresh failed:", err);
      } finally {
        try {
          const t1 = (typeof performance !== "undefined" && performance.now)
            ? performance.now() : Date.now();
          this.markLatency("topbar", t1 - t0);
        } catch (_) {}
      }
    },

    /* ─────── W3-T3: Worklist-only topbar refresh (push-driven) ────────────
     * Called when the server topbar push reports a changed worklist_sig.
     * Refetches /api/portal/worklist and re-renders ALERT + NEXT cells only,
     * leaving NAV / day-P&L / halt cell (already updated by the push) untouched.
     * Fail-soft: errors are swallowed so a stale worklist never breaks the shell.
     */
    async _refreshWorklistCells() {
      try {
        const worklist = await this.fetchJSON("/api/portal/worklist").catch(() => ({ items: [] }));
        const items = Array.isArray(worklist.items) ? worklist.items : [];
        const alertItem = items[0] || null;
        this.renderTopbarItem("alert", alertItem);
        const ACTIONABLE = new Set(["approve", "clear", "restart", "backfill"]);
        const nextItem = items.find(i => ACTIONABLE.has(i.action)) || items[1] || alertItem;
        this.renderTopbarItem("next", nextItem);
      } catch (e) {
        console.debug("_refreshWorklistCells failed:", e);
      }
    },

    /* ─────── Topbar ALERT/NEXT cell renderer ───────
     * Renders a worklist item into the alert or next cell.
     * cellId: "alert" | "next"
     * item:   worklist item (severity, kind, summary, action, link, ts) | null
     */
    renderTopbarItem(cellId, item) {
      const cell = document.getElementById(`topbar-${cellId}-cell`);
      const link = document.getElementById(`topbar-${cellId}`);
      if (!cell || !link) return;
      cell.classList.remove("sev-high", "sev-medium", "sev-low", "sev-none");
      if (!item) {
        link.textContent = "—";
        link.removeAttribute("href");
        cell.classList.add("sev-none");
        cell.title = cellId === "alert"
          ? "No unresolved findings"
          : "No pending decisions";
        return;
      }
      const severity = item.severity || "low";
      const summary = (item.summary || "").trim() || "(no summary)";
      // NEXT prefixes the verb so the cell reads as "approve VRTX (conf 78%)".
      // ALERT shows the bare summary so anomaly/cohort items read naturally.
      const text = (cellId === "next" && item.action)
        ? `${item.action} ${summary}`
        : summary;
      if (this.flashIfChanged) this.flashIfChanged(link, text);
      link.textContent = text;
      link.title = `${(item.kind || "").toUpperCase()}: ${summary}`;
      cell.title = link.title;
      // Link target — worklist items use either a page name ("strategies")
      // or "page?key=val" for drill-through (legacy "page#fragment" still
      // parses — see parseHash). Prepend # for hash routing.
      const target = item.link || "";
      if (target) {
        link.setAttribute("href", target.startsWith("#") ? target : `#${target}`);
      } else {
        link.removeAttribute("href");
      }
      cell.classList.add(`sev-${severity}`);
    },

    /* ─────── Topbar HALT cell renderer (GLANCE-01) ─────────────────────────
     * Drives #topbar-halt-cell from the /api/portal/halts/active response.
     * halts: array of halt objects | null (fetch failed / unknown state).
     *
     * Three states:
     *   null          → amber "⚠ ?" — halt status unavailable (NOT "no halts").
     *   []  (length 0)→ muted "—"  — confirmed no active halts.
     *   [..] (count>0)→ red ".halted" chip "⏹ N" — halts are active.
     *
     * unread: null when every book's halt state was read; else the books whose
     * halt state is unknown (#2582, [] when unnamed) — the title says so.
     * topbarHaltArgs(haltsData) maps the response to (halts, unread).
     *
     * The cell always links to #risk (where halt details live). The link href
     * is static in index.html so it works even before the first poll resolves.
     */
    topbarHaltArgs(haltsData) {
      // #2582: available false (or an error) is an unread halt set — none known is
      // unknown (null), never the confirmed-empty "—"; known halts still show.
      const unreadSet = !!haltsData && (haltsData.available === false || !!haltsData.error);
      let halts = (haltsData && Array.isArray(haltsData.halts)) ? haltsData.halts : null;
      if (unreadSet && halts && halts.length === 0) halts = null;
      const unread = unreadSet
        ? (Array.isArray(haltsData.unread_books) ? haltsData.unread_books.map(String) : [])
        : null;
      return [halts, unread];
    },

    renderTopbarHalt(halts, unread = null) {
      const cell = document.getElementById("topbar-halt-cell");
      const link = document.getElementById("topbar-halt");
      if (!cell || !link) return;
      const unreadNote = unread
        ? "halt state not read" + (unread.length ? " for " + unread.join(", ") : "")
        : null;

      if (halts === null) {
        // Unknown: fetch failed — show amber warning, NOT the reassuring "—".
        cell.classList.remove("halted");
        cell.classList.add("warn");
        const label = "⚠ ?";
        if (this.flashIfChanged) this.flashIfChanged(link, label);
        link.textContent = label;
        cell.title = unreadNote ? "Halt status unavailable — " + unreadNote : "Halt status unavailable — check connection";
      } else {
        cell.classList.remove("warn");
        const count = halts.length;
        const halted = count > 0;
        cell.classList.toggle("halted", halted);
        if (halted) {
          const label = `⏹ ${count}`;
          if (this.flashIfChanged) this.flashIfChanged(link, label);
          link.textContent = label;
          cell.title = `${count} active halt${count === 1 ? "" : "s"} — click to review` + (unreadNote ? ` (${unreadNote})` : "");
        } else {
          const label = "—";
          if (this.flashIfChanged) this.flashIfChanged(link, label);
          link.textContent = label;
          cell.title = "No active halts";
        }
      }
    },

    /* ─────── Latency annotation badges (dev-mode `?`) ─────── */
    markLatency(scope, ms) {
      // Find or create a latency badge in the topbar by default; per-page
      // initializers can pass a different scope and supply their own badge
      // host via data-latency-host="<scope>".
      let host;
      if (scope === "topbar") {
        host = document.querySelector(".topbar");
      } else {
        host = document.querySelector(`[data-latency-host="${scope}"]`);
      }
      if (!host) return;
      let badge = host.querySelector(`:scope > .latency-badge[data-scope="${scope}"]`);
      if (!badge) {
        badge = document.createElement("span");
        badge.className = "latency-badge";
        badge.dataset.scope = scope;
        host.appendChild(badge);
      }
      const rounded = Math.round(ms);
      badge.textContent = `[${rounded} ms]`;
      badge.classList.remove("fast", "mid", "slow");
      if (rounded < 100) badge.classList.add("fast");
      else if (rounded < 500) badge.classList.add("mid");
      else badge.classList.add("slow");
    },

    toggleDevMode() {
      document.body.classList.toggle("dev-mode");
    },

    /* ─────── Keyboard shortcut overlay (NAV-07) ─────── */

    /* Open/close the `?` shortcut overlay. Content is generated once from
     * the live keymaps (PAGE_KEYS, G_PAGE_KEYS, and VERBS from
     * command_palette.js) so it can never drift from the real bindings. */
    toggleShortcutsOverlay() {
      const el = document.getElementById("shortcuts-overlay");
      if (!el) return;
      const isOpen = el.classList.contains("open");
      if (isOpen) {
        el.classList.remove("open");
      } else {
        this._populateShortcutsOverlay();
        el.classList.add("open");
      }
    },

    /* Build overlay content from the LIVE keymaps at open time.
     * Sections:
     *   1. Number keys (PAGE_KEYS) — direct page jumps
     *   2. g-chord keys (G_PAGE_KEYS) — vim-style page jumps
     *   3. Command palette verbs (VERBS from SibylCmdK if available)
     *   4. Workspace hotkeys (static — Ctrl+1-9, Ctrl+Shift+S)
     *   5. Global utility keys (/, Ctrl+Shift+D, Cmd+K)
     */
    _populateShortcutsOverlay() {
      const body = document.getElementById("shortcuts-body");
      if (!body) return;

      const esc = s => String(s).replace(/[&<>"']/g, c => ({
        "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
      }[c]));

      /* Build a section HTML block: title + rows [{keys, desc}]. */
      const section = (title, rows) => {
        const rowsHtml = rows.map(({ keys, desc }) =>
          `<div class="shortcuts-row">` +
          `<span class="shortcuts-keys">${keys.map(k => `<kbd>${esc(k)}</kbd>`).join(" ")}</span>` +
          `<span class="shortcuts-desc">${esc(desc)}</span>` +
          `</div>`
        ).join("");
        return `<div class="shortcuts-section">` +
               `<div class="shortcuts-section-title">${esc(title)}</div>` +
               rowsHtml +
               `</div>`;
      };

      // Section 1: Number key page jumps (PAGE_KEYS — live binding).
      const numRows = Object.entries(PAGE_KEYS).map(([key, page]) =>
        ({ keys: [key], desc: page })
      );

      // Section 2: g-chord page jumps (G_PAGE_KEYS — live binding).
      const gRows = Object.entries(G_PAGE_KEYS).map(([key, page]) =>
        ({ keys: ["g", key === "," ? "," : key], desc: page })
      );

      // Section 3: Command-palette verbs.
      // SibylCmdK is the Palette instance exported by command_palette.js.
      // We reach VERBS via the palette's parsed-verb contract.  If not yet
      // loaded, list the known static set so the overlay is always useful.
      let verbRows;
      try {
        // command_palette.js exposes VERBS via App._cmdk._verbs (set below)
        // or we fall back to the static known list.
        const verbs = (App._cmdk && App._cmdk._verbs) || [
          "LIVE", "STRATEGIES", "RISK", "MODELS", "MARKETS", "AUDIT",
          "CHATOPS", "ARCHITECT", "SETTINGS", "GO", "HALT", "APPROVE", "ASK",
        ];
        verbRows = verbs.map(v => ({ keys: [v], desc: "palette verb" }));
      } catch (_) {
        verbRows = [{ keys: ["…"], desc: "open palette to see verbs" }];
      }

      // Section 4: Workspace hotkeys (static — wired in workspaces.js).
      const wsRows = [
        { keys: ["Ctrl+1–9"],  desc: "switch workspace by index" },
        { keys: ["Ctrl+⇧+S"], desc: "save current workspace" },
      ];

      // Section 5: Global utility.
      const utilRows = [
        { keys: ["⌘K / Ctrl+K"], desc: "open command palette" },
        { keys: ["?"],             desc: "this overlay" },
        { keys: ["/"],             desc: "focus page search input" },
        { keys: ["Ctrl+⇧+D"],    desc: "toggle dev-mode (latency badges)" },
      ];

      body.innerHTML =
        section("Number keys → page", numRows) +
        section("g + key → page", gRows) +
        section("Palette verbs (⌘K)", verbRows) +
        section("Workspaces", wsRows) +
        section("Global", utilRows);
    },

    /* Wire the overlay's close button + backdrop-click. Called from init(). */
    initShortcutsOverlay() {
      const backdrop = document.getElementById("shortcuts-overlay");
      if (!backdrop) return;
      // Close on backdrop click.
      backdrop.addEventListener("click", e => {
        if (e.target === backdrop) {
          backdrop.classList.remove("open");
        }
      });
      // Close button.
      const closeBtn = document.getElementById("shortcuts-close");
      if (closeBtn) {
        closeBtn.addEventListener("click", () => backdrop.classList.remove("open"));
      }
      // Escape closes the overlay (handled in initKeyboard via the global
      // Escape listener in command_palette.js; also add here for defence-in-depth).
      document.addEventListener("keydown", e => {
        if (e.key === "Escape" && backdrop.classList.contains("open")) {
          backdrop.classList.remove("open");
          e.stopPropagation();
        }
      });
    },

    tickClock() {
      const d = new Date();
      const hh = String(d.getHours()).padStart(2, "0");
      const mm = String(d.getMinutes()).padStart(2, "0");
      const ss = String(d.getSeconds()).padStart(2, "0");
      const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "";
      const el = document.getElementById("clock");
      if (el) el.textContent = `${hh}:${mm}:${ss} ${tz.split("/").pop() || ""}`;
    },

    /* ─────── Cmd-K command palette ─────── */
    initCmdK() {
      const trigger = document.getElementById("cmdk-trigger");
      const backdrop = document.getElementById("cmdk");
      const input = document.getElementById("cmdk-input");
      const results = document.getElementById("cmdk-results");
      let focusedIdx = 0;
      let entries = [];

      const open = () => {
        backdrop.classList.add("open");
        input.value = "";
        focusedIdx = 0;
        this.refreshCmdKEntries().then(es => {
          entries = es;
          this.renderCmdKResults(es, "", focusedIdx);
        });
        setTimeout(() => input.focus(), 10);
      };
      const close = () => backdrop.classList.remove("open");

      trigger.addEventListener("click", open);
      backdrop.addEventListener("click", e => {
        if (e.target === backdrop) close();
      });
      input.addEventListener("input", () => {
        const q = input.value.toLowerCase();
        const filtered = q
          ? entries.filter(e => (e.label + " " + e.group).toLowerCase().includes(q))
          : entries;
        focusedIdx = 0;
        this.renderCmdKResults(filtered, q, focusedIdx);
      });
      input.addEventListener("keydown", e => {
        const filtered = entries.filter(en => {
          const q = input.value.toLowerCase();
          return !q || (en.label + " " + en.group).toLowerCase().includes(q);
        });
        if (e.key === "Escape") { close(); }
        else if (e.key === "ArrowDown") { focusedIdx = Math.min(focusedIdx + 1, filtered.length - 1); this.renderCmdKResults(filtered, input.value, focusedIdx); e.preventDefault(); }
        else if (e.key === "ArrowUp") { focusedIdx = Math.max(focusedIdx - 1, 0); this.renderCmdKResults(filtered, input.value, focusedIdx); e.preventDefault(); }
        else if (e.key === "Enter") { const target = filtered[focusedIdx]; if (target) { close(); target.action(); } }
      });
      App._cmdk = { open, close };
    },

    async refreshCmdKEntries() {
      const entries = PAGES.map(p => ({
        label: p.charAt(0).toUpperCase() + p.slice(1),
        group: "page",
        action: () => this.navigate(p),
      }));
      // Best-effort enrich with strategies and models
      try {
        const s = await this.fetchJSON("/api/strategies");
        for (const st of (s.strategies || []).slice(0, 50)) {
          entries.push({
            label: st.strategy,
            group: "strategy",
            action: () => this.navigate("strategies"),
          });
        }
      } catch (_) {}
      try {
        const m = await this.fetchJSON("/api/models");
        if (Array.isArray(m)) {
          for (const md of m.slice(0, 80)) {
            entries.push({
              label: md.model_id,
              group: "model · " + (md.status || "?"),
              action: () => this.navigate("models"),
            });
          }
        }
      } catch (_) {}
      return entries;
    },

    renderCmdKResults(items, _q, focusedIdx) {
      const results = document.getElementById("cmdk-results");
      results.innerHTML = items.slice(0, 40).map((e, i) => `
        <div class="cmdk-result ${i === focusedIdx ? 'focused' : ''}" data-i="${i}">
          <span>${this.escapeHtml(e.label)}</span>
          <span class="group">${this.escapeHtml(e.group)}</span>
        </div>
      `).join("");
      results.querySelectorAll(".cmdk-result").forEach(el => {
        el.addEventListener("click", () => {
          const i = parseInt(el.dataset.i, 10);
          const target = items[i];
          if (target) { App._cmdk.close(); target.action(); }
        });
      });
    },

    /* ─────── Keyboard shortcuts ─────── */
    initKeyboard() {
      document.addEventListener("keydown", e => {
        const tag = (e.target && e.target.tagName) || "";
        const editing = ["INPUT", "TEXTAREA", "SELECT"].includes(tag);

        // cmd/ctrl+K opens palette regardless
        if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
          e.preventDefault();
          App._cmdk.open();
          return;
        }
        if (editing) return;

        // Numbers 1-9 jump to numbered page
        if (PAGE_KEYS[e.key]) {
          this.navigate(PAGE_KEYS[e.key]);
          return;
        }

        // g-prefix: g l, g s, g r etc
        if (e.key === "g") {
          this.state.gPrefix = true;
          setTimeout(() => { this.state.gPrefix = false; }, 800);
          return;
        }
        if (this.state.gPrefix) {
          this.state.gPrefix = false;
          if (G_PAGE_KEYS[e.key]) {
            this.navigate(G_PAGE_KEYS[e.key]);
            return;
          }
        }

        // / focuses first input on page
        if (e.key === "/") {
          const inp = document.querySelector("#page-root input[type=text], #page-root input[type=search]");
          if (inp) { inp.focus(); e.preventDefault(); }
        }

        // NAV-07: ? opens the keyboard-shortcut overlay (universal convention).
        // Dev-mode was moved off `?` to Ctrl+Shift+D (handled below).
        if (e.key === "?") {
          App.toggleShortcutsOverlay();
          e.preventDefault();
        }
      });

      // NAV-07: Ctrl+Shift+D toggles dev-mode (latency badge overlay).
      // Moved off `?` so `?` can open the shortcut overlay per universal convention.
      document.addEventListener("keydown", e => {
        if ((e.ctrlKey || e.metaKey) && e.shiftKey && e.key.toLowerCase() === "d") {
          App.toggleDevMode();
          e.preventDefault();
        }
      });
    },

    /* ─────── Formatting helpers ─────── */
    fmtUSD(usd) {
      if (usd === null || usd === undefined || isNaN(usd)) return "—";
      const sign = usd < 0 ? "-" : "";
      const abs = Math.abs(usd);
      if (abs >= 1e6) return `${sign}$${(abs / 1e6).toFixed(2)}M`;
      if (abs >= 1e3) return `${sign}$${(abs / 1e3).toFixed(1)}k`;
      return `${sign}$${abs.toFixed(2)}`;
    },
    fmtUSDDelta(usd) {
      if (usd === null || usd === undefined || isNaN(usd)) return "—";
      const sign = usd >= 0 ? "+" : "−";
      const abs = Math.abs(usd);
      if (abs >= 1e6) return `${sign}$${(abs / 1e6).toFixed(2)}M`;
      if (abs >= 1e3) return `${sign}$${(abs / 1e3).toFixed(1)}k`;
      return `${sign}$${abs.toFixed(2)}`;
    },
    fmtPct(pct, digits) {
      if (pct === null || pct === undefined || isNaN(pct)) return "—";
      digits = digits == null ? 2 : digits;
      const sign = pct >= 0 ? "+" : "";
      return `${sign}${pct.toFixed(digits)}%`;
    },
    fmtAge(seconds) {
      if (seconds === null || seconds === undefined) return "—";
      if (seconds < 60) return `${Math.floor(seconds)}s`;
      if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
      if (seconds < 86400) return `${Math.floor(seconds / 3600)}h`;
      return `${Math.floor(seconds / 86400)}d`;
    },
    escapeHtml(s) {
      if (s === null || s === undefined) return "";
      return String(s).replace(/[&<>"']/g, c => ({
        "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
      }[c]));
    },
    flash(el) {
      if (!el) return;
      el.classList.add("pulse-update");
      setTimeout(() => el.classList.remove("pulse-update"), 450);
    },

    /* ─────── Empty / error / loading state helpers (EMPTY-04) ─────────
     *
     * Routes through the existing `empty_states.css` classes so all pages
     * get a consistent, styled placeholder rather than a faint `class="muted"`
     * string that the operator can't distinguish from a "no data" good state.
     *
     * All three helpers replace the children of `mountEl` so callers don't
     * need to clear first.  Backend-derived strings are always set via
     * `textContent` (never innerHTML) to prevent XSS — the dashboard runs
     * under CSP `script-src 'self'` and we keep it clean.
     *
     * Usage:
     *   App.renderLoading(el)                     → shimmer skeleton line
     *   App.renderEmpty(el, "No data to show")    → empty-state icon + text
     *   App.renderError(el, err.message)           → red error-state box
     */

    /* Render a loading skeleton into `mountEl`. `label` defaults to
     * "loading…" and is displayed as a small muted caption above the
     * shimmer bar.  The shimmer uses the `.skeleton` CSS keyframe already
     * defined in `portal.css`. */
    renderLoading(mountEl, label) {
      if (!mountEl) return;
      label = label || "loading…";
      const wrap = document.createElement("div");
      wrap.className = "empty-state";
      const cap = document.createElement("span");
      cap.className = "hint";
      cap.textContent = String(label);   // textContent — no XSS risk even for labels
      const bar = document.createElement("div");
      bar.className = "skeleton";
      bar.style.cssText = "width:80%;height:10px;border-radius:2px;margin-top:6px";
      wrap.appendChild(cap);
      wrap.appendChild(bar);
      mountEl.replaceChildren(wrap);
    },

    /* Render a styled empty state into `mountEl`.
     * `message` is the human-readable explanation (e.g. "No candidates
     * this run" or "No active halts — all clear").  Not HTML-escaped by
     * the caller; we set it via textContent. */
    renderEmpty(mountEl, message) {
      if (!mountEl) return;
      const wrap = document.createElement("div");
      wrap.className = "empty-state";
      const icon = document.createElement("div");
      icon.className = "icon";
      icon.textContent = "○";  // neutral circle — not a warning symbol
      const title = document.createElement("div");
      title.className = "title";
      title.textContent = String(message || "Nothing here");
      wrap.appendChild(icon);
      wrap.appendChild(title);
      mountEl.replaceChildren(wrap);
    },

    /* Render a styled error state into `mountEl`.
     * `message` may come from a backend `Error` object or an API error
     * string — it is ALWAYS set via `textContent` to prevent XSS. */
    renderError(mountEl, message) {
      if (!mountEl) return;
      const wrap = document.createElement("div");
      wrap.className = "error-state";
      const title = document.createElement("div");
      title.className = "title";
      title.textContent = "Load failed";
      const detail = document.createElement("div");
      detail.className = "detail";
      detail.textContent = String(message || "unknown error");  // textContent — never innerHTML
      wrap.appendChild(title);
      wrap.appendChild(detail);
      mountEl.replaceChildren(wrap);
    },
  };

  document.addEventListener("DOMContentLoaded", () => App.init());
})();
