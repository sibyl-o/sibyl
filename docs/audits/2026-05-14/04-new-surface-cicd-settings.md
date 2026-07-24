# W4 — New-surface audit: `cicd.html` + `settings.html`

**Date**: 2026-05-14
**Scope**: two dashboard page fragments added between the 2026-05-02 audit and today.
**Verdicts**:
- `cicd.html` → **CLEAN (1 LOW)** — no inline-script CSP bypass, all dynamic strings flow through `App.escapeHtml`, `<a href>` interpolation uses a server-trusted numeric id.
- `settings.html` → **HAS ISSUES (1 MEDIUM + 2 LOW)** — `StatCard.render` writes its `delta` argument via `innerHTML` with no escaping (verified in `stat-card.js:32-42`), and `settings.html:178` passes an operator-supplied audit-trail `reason` through. That's a stored-XSS chain (operator-types-reason → audit-trail JSONL → unescaped innerHTML on next page visit). CSRF + ADMIN + RBAC gating on the two mutating endpoints verified independently.

Both pages run under the same CSP-nonce + Bearer + CSRF substrate the May 2 audit installed (`ops_dashboard.py:1828-1859` Bearer, `:1869-1910` CSP, `:1943-1989` CSRF) and the `_stamp_csp_nonce` regex (`portal_routes.py:296-309`) injects the per-process nonce onto every bare `<script>` tag at fragment-read time. No new CSP, auth, or mutation pattern was introduced.

The May 2 critical findings (CSP `'unsafe-inline'`, Grafana-proxy no-auth, settlement→WS gap, halt write non-atomic, model registry split-brain) do **not** apply to these two pages — they don't proxy Grafana, don't write halts (call existing audited endpoints), don't subscribe to settlements, and don't touch the model registry.

---

## 1. `cicd.html` — CI/CD self-hosted runner page

### 1a. Template inventory

| Item | Count | Location |
|---|---|---|
| `<script>` blocks | 1 (bare, picks up CSP nonce via `_stamp_csp_nonce`) | `cicd.html:44` |
| Inline event handlers (`on*=`) | 0 | — |
| `innerHTML =` sites | 3 | `cicd.html:63`, `:111`, `:160` |
| `outerHTML =` / `insertAdjacentHTML` | 0 | — |
| `fetch()` calls | 1 (via `App.fetchJSON`) → `/api/portal/cicd` | `cicd.html:52` |
| Form / form-action | 0 | — |
| Query-param consumption | 0 | — |
| External resources / iframes | 0 (Phase L.14 removed Grafana iframes) | — |

### 1b. Backing routes

| Route | Method | Auth | Source | Mutates |
|---|---|---|---|---|
| `/pages/cicd` (fragment) | GET | `require_role(ANALYST)` + Bearer middleware + CSRF-exempt (GET) | `portal_routes.py:1371-1384` | N |
| `/api/portal/cicd` | GET | `require_role(ANALYST)` | `portal_routes.py:1810-1822` → `_read_cicd_payload` `:747-897` | N |

`_read_cicd_payload` calls three local subprocesses (all 5s/3s/2s timeouts):
1. `gh run list --limit 20 --json …` (line 770-802)
2. `systemctl --user show actions.runner.raold-sibyl.gmk-nucbox.service …` (line 807-831)
3. `pgrep -af Runner.Listener` fallback (line 844-868)
4. tail of `/home/sibyl/gh-runner/_diag/Runner_*.log` (line 873-894)

All four are **read-only**. No state mutation.

### 1c. XSS sinks

| Sink | Source | Escaped? | Verdict |
|---|---|---|---|
| `r.displayTitle` → `title=…` (line 126) | gh CLI JSON | ✓ `App.escapeHtml` | OK |
| `r.name` → text (line 127) | gh CLI JSON | ✓ `App.escapeHtml` | OK |
| `r.headBranch` (line 130) | gh CLI JSON | ✓ `App.escapeHtml` | OK |
| `r.event` (line 134) | gh CLI JSON | ✓ `App.escapeHtml` | OK |
| log_tail lines (line 161) | runner Runner_*.log on disk | ✓ `App.escapeHtml` per line | OK |
| `errors.join("; ")` (line 111) | local-only error strings | ✓ `App.escapeHtml` | OK |
| `r.databaseId` → href (line 142) | gh CLI JSON (always numeric) | ✗ raw interpolation into href | **LOW** — see C-1 |

### 1d. Findings

**C-1 (LOW) — Unescaped `databaseId` in href.**
`cicd.html:142`:
```js
`<a class="muted" href="https://github.com/sibyl-o/sibyl/actions/runs/${r.databaseId}" target="_blank" rel="noopener">${r.databaseId}</a>`
```
`databaseId` comes from `gh run list --json …,databaseId,…` and gh's docs type it as an integer, so in practice this is `123456789`. But the value is not coerced or escaped — a compromised gh binary returning a non-numeric value (e.g. `"123\" onmouseover=alert(1) x=\""`) would break out of the attribute. Threat surface is the locally-installed `gh` binary, so impact is minimal. Mitigation: wrap with `App.escapeHtml(String(r.databaseId))` or coerce via `Number(r.databaseId) | 0`. Same fix recommendation applies to the text-node usage at the end of the same template literal (also unescaped, same source).

**No CRITICAL / HIGH / MEDIUM findings.**

### 1e. Pattern verification vs known-good `live.html`

- Inline `<script>` block uses bare `<script>` — `_stamp_csp_nonce` regex at `portal_routes.py:293,309` matches `<script>` exactly and rewrites to `<script nonce="…">`. ✓
- All dynamic strings into `innerHTML` use `App.escapeHtml`. ✓
- `fetch` goes through `App.fetchJSON` which adds the Bearer + X-API-Key + X-CSRF-Token headers (`portal.js:185-217`). ✓
- No `dangerouslySetInnerHTML`-equivalent string concat that bypasses escaping.

---

## 2. `settings.html` — ADMIN configuration page

### 2a. Template inventory

| Item | Count | Location |
|---|---|---|
| `<script>` blocks | 1 (bare) | `settings.html:59` |
| Inline event handlers (`on*=`) | 2 generated by `DenseTable.render` row template (escaped via `App.escapeHtml`) | `settings.html:119-120` |
| `innerHTML =` sites | 1 | `settings.html:124` |
| `outerHTML =` / `insertAdjacentHTML` | 0 | — |
| `fetch()` calls (via `App.fetchJSON`) | 2 | `/api/strategies` (`:106`), `/api/audit-trail?overrides_only=true&limit=1` (`:167`) |
| `ActionPanel.callApi` mutating calls | 2 | `/api/portal/halt-strategy` (`:213`), `/api/portal/clear-killswitch` (`:218`) |
| Form / form-action | 0 (uses `<input>` + JS click) | — |
| Query-param consumption | 0 | — |
| `localStorage` mutations | 2 | `:86` set api-key, `:96` removeItem |
| Cookie writes | 3 | `:78-80`, `:89-91`, `:98-99` — `sibyl-api-key` mirror |

### 2b. Backing routes

| Route | Method | Auth | Source | Mutates |
|---|---|---|---|---|
| `/pages/settings` (fragment) | GET | `require_role(ANALYST)` + Bearer | `portal_routes.py:1371-1384` | N |
| `/api/strategies` | GET | `require_role(ANALYST)` | `ops_dashboard.py:2071-2280+` | N |
| `/api/audit-trail` | GET | `require_role(ANALYST)` | `portal_routes.py:1388-1460` | N |
| **`/api/portal/halt-strategy`** | POST | **`require_role(ADMIN)`** + CSRF double-submit + strategy regex `^[A-Za-z0-9_.\-]{1,64}$` + rate-limit (Retry-After) | `portal_routes.py:1464-1508` | **Y** (writes halt file, audit-trail row, event-bus emit) |
| **`/api/portal/clear-killswitch`** | POST | **`require_role(ADMIN)`** + CSRF + regex + rate-limit | `portal_routes.py:1510-1551` | **Y** (renames halt file to `{strategy}.cleared.<ts>`, audit-trail row, event-bus emit) |

Mutating endpoint count: **2**. Both are guarded by:
- Bearer-middleware token check (`ops_dashboard.py:1828-1859`, `hmac.compare_digest`).
- ADMIN role check (`require_role(Role.ADMIN)`, `auth.py:109-171`).
- CSRF double-submit cookie + `X-CSRF-Token` header (`ops_dashboard.py:1943-1989`).
- Strategy-name allowlist regex (`portal_routes.py:_STRATEGY_NAME_RE`).
- Rate-limit cooldown emitting `Retry-After`.
- Append-only `AuditTrail.log_operator_override(override_type="kill_switch_manual", …)`.
- Event-bus emit `kill_switch_change` so other tabs reload.

### 2c. XSS sinks

| Sink | Source | Escaped? | Verdict |
|---|---|---|---|
| `r.strategy` in `onclick="window.__sibylHalt('…')"` (line 119-120) | server (filesystem-derived, no external input) | ✓ via `App.escapeHtml` | LOW — see C-2 |
| `r.halted` ternary `'pill halted'/'armed'` (line 116) | bool | OK | OK |
| `${err}` → `<div class="page-error">${err}</div>` (line 124) | `Error.message` from `fetchJSON` (= server `j.detail` or `j.error`) | ✗ raw template-string interpolation | LOW — see C-3 |
| `${reason}` / `${evt.contract_id}` (lines 178-179) into `StatCard.render` `delta` | audit-trail event (operator-supplied) | ✗ — `StatCard.render` writes via `innerHTML` (verified `stat-card.js:32-42`) | **MEDIUM — see C-4** |
| `<span class="pill ${r.halted ? 'halted' : 'armed'}">${r.halted ? 'HALTED' : 'ARMED'}</span>` (line 116) | hardcoded strings | OK | OK |
| API-key input echoed back as `•` mask (line 73) | localStorage | masked, no XSS | OK |

### 2d. Findings

**C-2 (LOW) — `escapeHtml` inside JS-string-inside-HTML-attribute (onclick).**
`settings.html:119-120`:
```js
`<button class="success" onclick="window.__sibylClearHalt('${App.escapeHtml(r.strategy)}')">clear</button>`
```
`App.escapeHtml` (portal.js:787-792) outputs HTML entities: `&#39;` for `'`. When the browser parses the `onclick=` attribute it HTML-decodes the value first, then re-parses as JS. A strategy name containing `'` would, after HTML-decode, terminate the JS string literal and inject code. In the current threat model strategy names are server-side filesystem-derived (paper book filenames, festina, attribution rollups via `compute_attribution`; see `ops_dashboard.py:2161-2247`) — none are operator-input or scrapable from external sources. **Identical pattern exists in `strategies.html:138-139` which passed the May 2 audit**, so this is an inherited convention, not a regression. Recommended hardening (defense-in-depth): replace template strings with `addEventListener` using `dataset` (the pattern `live.html:202` already uses — `data-clear-strategy="${App.escapeHtml(h.strategy)}"`). Same fix would simultaneously close C-2 across both files.

**C-3 (LOW) — `${err}` raw-interpolated into innerHTML on fetch error.**
`settings.html:124`:
```js
document.getElementById("settings-strategies-table").innerHTML = `<div class="page-error">${err}</div>`;
```
`err` is an `Error` whose `.message` comes from `fetchJSON`'s `j.detail || j.error || msg` (portal.js:213). All `/api/strategies` server-side error messages are non-user-controlled string literals or formatted backtrace-class names; `_safe_error` is applied to `halt-strategy`/`clear-killswitch` errors. Even so, the err object stringifies to `Error: <message>` with no escaping, and a future server-side change that echoes user input into a `detail` would XSS. **Same pattern at `live.html:226, 330, 466, 538, 562, 601, 661`** — inherited from May 2-audited code. Recommended hardening: `… = '<div class="page-error">' + App.escapeHtml(String(err)) + '</div>'`. Fix together with C-2.

**C-4 (MEDIUM) — Stored XSS: audit-trail `reason` flows unescaped into `StatCard.delta` via `innerHTML`.**

`settings.html:166-181` reads `/api/audit-trail?overrides_only=true&limit=1` and passes the event's `reason` and `contract_id` directly into `StatCard.render({... delta: …})`:
```js
const reason = evt.reason || evt.override_type || "";
W.StatCard.render(strip.querySelector("[data-stat=settings-last-action]"), {
  title: "LAST OPERATOR ACTION",
  value: ago,
  delta: reason ? `${reason}` + (evt.contract_id ? ` · ${evt.contract_id}` : "") : ts.slice(0, 19),
});
```

`StatCard.render` (`stat-card.js:32-42`) writes the entire card via `root.innerHTML = \`…<div class="stat-delta …">${opts.delta == null ? "" : opts.delta}</div>…\`` — `opts.delta` is **not escaped**. Same applies to `opts.value`, `opts.title`, `opts.subtitle`.

The data flow is a genuine stored-XSS chain:
1. Operator clicks "halt" → `window.prompt("Halt reason …", "manual_halt_via_portal")` (`settings.html:211`) → `body.reason` is operator-typed free text.
2. `POST /api/portal/halt-strategy` (`portal_routes.py:1464-1508`) does **not** sanitise `body.reason` — only validates `body.strategy` against `_STRATEGY_NAME_RE`. Reason is passed through to `halt_file(strategy, reason)` and stamped into the audit-trail JSONL via `AuditTrail.log_operator_override(reason=f"halt {strategy}: {reason}", …)`.
3. On the next visit to `/settings`, `renderStrip` fetches the most-recent override and pipes it into `StatCard.delta` → `innerHTML` → executes as HTML.

**Threat model**: the attacker IS the operator (only ADMIN can hit halt-strategy), so this is self-XSS unless the operator pastes a payload prompted by a social-engineering vector (phishing email, malicious doc, "support" chat). Because the audit-trail is also read on the **Audit page** and several dashboards, a single bad reason persists and triggers across surfaces. CSP nonce blocks `<script>` injection, but `<img onerror>`, `<svg onload>`, and CSS-injected exfil paths still fire under the current CSP (`style-src 'self' 'unsafe-inline'`).

**Fix** (one-liner, no widget refactor needed):
```js
delta: App.escapeHtml(reason ? reason + (evt.contract_id ? " · " + evt.contract_id : "") : ts.slice(0, 19))
```
**Long-term fix**: harden `StatCard.render` to escape `delta`/`value`/`subtitle`/`title` at the widget boundary; audit every other StatCard caller for the same pattern.

### 2e. Mutation flow

```
Operator clicks "halt" → window.prompt("Halt reason …")
  → ActionPanel.callApi(POST /api/portal/halt-strategy, {strategy, reason}, null)
    → App.fetchJSON adds Authorization, X-API-Key, X-CSRF-Token
      → BearerAuthMiddleware verifies token (hmac.compare_digest)
        → CsrfMiddleware verifies cookie==header (hmac.compare_digest)
          → require_role(ADMIN) checks X-API-Key against SIBYL_DASHBOARD_ADMIN_KEY
            → strategy regex + cooldown
              → halt_file() writes data/halts/<strategy>.halt
              → AuditTrail.log_operator_override(override_type="kill_switch_manual", …)
              → event_bus.publish({event: "kill_switch_change", …})
```

No chatops approval gate (no `ChatActions.enqueue` → operator-approves-via-Telegram) for these two endpoints. This is **by design** — `halt-strategy` / `clear-killswitch` are the operator's manual emergency lever; routing them through a Telegram approval queue would create a circular dependency (the operator IS the approver). The chatops approval pattern in `chat_ops/actions.py` is reserved for `agent` / `analyst`-initiated mutations, not direct operator action via the ADMIN-key-gated portal. Verified by reading `chat_ops/actions.py:VALID_KINDS` — kinds are `digest`, `scraper`, `lessons_export`, `task`, `vote`; none correspond to halt/clear. **No regression vs the documented chatops contract.**

### 2f. Pattern verification vs known-good pages

| Pattern | `settings.html` | `strategies.html` (May-2 audited) | Match? |
|---|---|---|---|
| Bare `<script>` (nonce-stamped at fragment-read) | ✓ line 59 | ✓ line 24 | ✓ |
| `App.fetchJSON` for all server reads | ✓ lines 106, 167 | ✓ | ✓ |
| `ActionPanel.callApi` for mutations | ✓ lines 213, 218 | ✓ lines 156-167 in strategies | ✓ |
| `escapeHtml` in onclick generation | ✓ line 119-120 | ✓ line 138-139 | ✓ (inherited LOW) |
| `${err}` raw into innerHTML | ✓ line 124 | ✓ matches live.html | ✓ (inherited LOW) |
| API-key written ONLY via localStorage + SameSite=Strict cookie | ✓ line 86, 89-91 | n/a | new pattern, properly gated by `_secure` HTTPS check |
| `window.prompt` for reason | ✓ line 211 | ✓ | ✓ |

---

## 3. Mutating endpoints called by these pages (summary)

| Page | Endpoint | Method | Auth stack | Chatops approval? | Verdict |
|---|---|---|---|---|---|
| `settings.html` | `/api/portal/halt-strategy` | POST | Bearer + CSRF + ADMIN + regex + rate-limit + audit-trail | No (by design — operator direct lever) | OK |
| `settings.html` | `/api/portal/clear-killswitch` | POST | Bearer + CSRF + ADMIN + regex + rate-limit + audit-trail | No (by design) | OK |
| `cicd.html` | _(none)_ | — | — | — | — |

Total mutating endpoints across both pages: **2**. Both correctly gated; chatops approval is intentionally bypassed for operator-initiated emergency halts (not a chatops-managed kind).

---

## 4. Auth-bypass smoke results (live anchor, 2026-05-14 22:02 UTC)

All requests against `https://sibyl.oldham.io`. Cloudflare Access sits in front of the FastAPI Bearer middleware, so 401 is returned from the edge before the dashboard sees the request.

| Attempt | URL | Status |
|---|---|---|
| No auth header | `GET /cicd` | **401** ✓ |
| No auth header | `GET /settings` | **401** ✓ |
| No auth header | `GET /pages/cicd` | **401** ✓ |
| No auth header | `GET /pages/settings` | **401** ✓ |
| Query-param key bypass | `GET /pages/cicd?api_key=foo` | **401** ✓ |
| Query-param key bypass | `GET /pages/settings?api_key=foo` | **401** ✓ |
| Invalid X-API-Key | `GET -H 'X-API-Key: foo' /pages/cicd` | **401** ✓ |
| No auth header | `GET /api/portal/cicd` | **401** ✓ |
| No auth header | `POST /api/portal/halt-strategy '{"strategy":"test"}'` | **401** ✓ |

CSP header captured on the 401 response confirms `'unsafe-inline'` is **absent** from `script-src` and the per-process nonce is present:

```
script-src 'self' 'nonce-lqozy8ibWR4odnUXVpRWz2M_K6a8Xuv8Arj0RVCPnu0' https://static.cloudflareinsights.com
```

Note: the **query-param `?api_key=` fallback DOES exist** in the FastAPI dependency (`auth.py:131-140`, `APIKeyQuery(name="api_key")`). It is intentional — exists for iframes and WebSocket connections that can't set headers. The CF Access wrapper means an attacker still cannot exercise it from an external origin without a CF Access cookie. Within the trust boundary (after CF Access) the May 2 audit accepted this as the documented escape hatch. **No regression in cicd/settings.**

---

## 5. Summary table

| File | CRITICAL | HIGH | MEDIUM | LOW | Verdict |
|---|---|---|---|---|---|
| `cicd.html` | 0 | 0 | 0 | 1 (C-1 unescaped `databaseId` in href/text — gh-CLI-trusted source) | CLEAN |
| `settings.html` | 0 | 0 | **1** (C-4 stored-XSS via audit-trail reason → StatCard.delta innerHTML) | 2 (C-2 escapeHtml-in-onclick, C-3 raw `${err}` in innerHTML) | HAS ISSUES |

Highest-severity finding across both pages: **MEDIUM** (C-4 — operator-supplied audit-trail `reason` flows unescaped through `StatCard.render` `delta` into `innerHTML`. Same risk likely exists wherever StatCard.render is invoked with user-controlled strings — separate audit of all StatCard call sites recommended).

**Recommended follow-up**:
- **P2 (C-4)** — fix `settings.html:178-181` immediately by wrapping the `delta` string in `App.escapeHtml`. In parallel, audit every call to `W.StatCard.render` across `static/portal/pages/*.html` for `value`/`delta`/`subtitle` that come from external data, and either (a) harden `stat-card.js` to escape on assignment, or (b) escape at each call site. Until done, treat the audit-trail `reason` field as an XSS sink.
- **P3 (C-2)** — replace template-literal onclick generation in `settings.html:119-120` (and `strategies.html:138-139`) with `addEventListener` over `data-*` attributes — kills C-2 fleet-wide.
- **P3 (C-3)** — pre-escape `err` in `innerHTML` template strings across `settings.html:124` and `live.html:{226,330,466,538,562,601,661}` — kills C-3 fleet-wide.
- **P4 (C-1)** — coerce `r.databaseId` via `Number()` before interpolation in `cicd.html:142` (defensive, gh-CLI is trusted today).

The May 2 audit's CRITICAL findings (CSP `'unsafe-inline'`, Grafana-proxy no-auth, settlement→WS gap, halt write non-atomic, model registry split-brain) and HIGH findings (WS slow-consumer DoS, no replay, query-param key, no Origin check on WS, deprecated `@app.on_event`, stored-XSS via worklist/lessons) are **not present** in these two new pages. The CSP nonce stamping at fragment-read time means any future inline `<script>` automatically inherits the audited CSP posture without requiring per-page review.
