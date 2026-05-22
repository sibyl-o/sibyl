# Tier 2 — Never-Audited Surface

**Pages reviewed**: `paper-trading.html` (NEW from PR #351), `paper-soak.html`, `sports.html`, `tomorrow.html`, `prs.html`.

Each row in the per-page tables below carries: sink/endpoint, owner, verdict (OK / DEFENSE-IN-DEPTH / FAIL), and a brief rationale. Pattern principle (May-02 + ADR-006 §C2): **all `innerHTML` interpolations escape unless the interpolated value is provably non-string**.

## Auth — page fragments

`portal_routes.py:2268 @router.get("/pages/{name}")` requires `Role.ANALYST`. The `PAGES` allowlist (`portal_routes.py:77-111`) contains all 17 page slugs including the 5 audited here. Unauthed GET returns 401; unknown slug returns 404. ✅

## Auth — mutating endpoints called by these pages

| Endpoint | Method | Caller | Backend role | Verdict |
|---|---|---|---|---|
| `/api/portal/prs/{n}/merge` | POST | `prs.html:394` | `Role.ADMIN` (`portal_routes.py:3057`) | ✅ |
| `/api/portal/opportunities/refresh` | POST | `sports.html:651,666` | `Role.ANALYST` (`portal_routes.py:5423`) | ✅ |

No other mutating endpoints called by the audited pages.

## OpenAPI coverage

```
$ grep -E '/api/portal/(paper_soak|paper_trading|validator_progress|prs|tomorrow|opportunities/(snapshot|refresh))' \
    docs/api/portal_openapi.yaml
  /api/portal/paper_soak:
  /api/portal/paper_soak/{domain}:
  /api/portal/paper_trading:
  /api/portal/validator_progress:
  /api/portal/prs:
  /api/portal/prs/{pr_number}:
  /api/portal/prs/{pr_number}/merge:
  /api/portal/tomorrow:
  /api/portal/opportunities/snapshot:
  /api/portal/opportunities/refresh:
```

All 10 endpoints called by the 5 pages have OpenAPI entries. PR #140's `--strict-added` gate in `test.yml` enforces this on future drift. ✅

## Per-page XSS sink tables

Method: `rg -n 'innerHTML\s*[+]?=' <page>.html` then classify each interpolation by whether the value is a Number, a literal, an `App.escapeHtml(...)` wrapper, or raw.

### `paper-trading.html` (9 sink lines)

| Line | Pattern | Verdict |
|---|---|---|
| 228 | `<strong>${App.escapeHtml(book)}</strong> ... ${App.escapeHtml(domain)}` | ✅ |
| 246 | `... domain=${App.escapeHtml(domain)}` | ✅ |
| 267 | `positions load failed: ${App.escapeHtml(err.message ...)}` | ✅ |
| 275 | static string, no interp | ✅ |
| 307 | static string | ✅ |
| 332 | static string | ✅ |
| 341 | static string | ✅ |
| 370 | static string | ✅ |
| 451 | `${App.escapeHtml(err.message || String(err))}` | ✅ |
| 173 | `data-book="${App.escapeHtml(String(r.book ...))}` (table render) | ✅ |
| 193 | `<span class="badge">${App.escapeHtml(r.soak_verdict)}</span>` | ✅ |

PR #351 lifted the May-02 idiom cleanly; no new XSS surface. ✅

### `paper-soak.html` (1 sink line)

Single error-state writer wrapping `App.escapeHtml(String(err))`. ✅

### `sports.html` (16 sink lines)

| Line | Pattern | Verdict |
|---|---|---|
| 757 | `<span><strong>${count}</strong> opportunit...` — `count` is a Number from `.length` | ⚠ DEFENSE-IN-DEPTH (safe by type, but the principle says wrap) |
| 1061 | `${App.escapeHtml(op.contract_id || "—")}` | ✅ |
| 1078 | `${App.escapeHtml(k)}` / `${App.escapeHtml(String(v))}` | ✅ |
| 1109 | `${App.escapeHtml(String(next))}` | ✅ |
| 1111 | `<strong>${humanStatus(dom.status, dom.season_label).toUpperCase()}</strong>` — `dom.status` / `dom.season_label` are server-controlled strings; `humanStatus()` does not escape | **⚠ FAIL — Tier 3 target** |
| (other 11 lines) | static or numeric or `App.escapeHtml`-wrapped | ✅ |

`sports.html:1111` is the only unescaped string interpolation on the page. Risk is low (DB-sourced enum), but matches the bug-class the May-02 audit flagged.

### `tomorrow.html` (9 sink lines)

All 9 writers wrap with `App.escapeHtml(String(...))` or `App.escapeHtml(error)`. ✅

### `prs.html` (5 sink lines)

| Line | Pattern | Verdict |
|---|---|---|
| 106 | `data-stat="${k}"` where `k` is from a hardcoded array of 5 literals | ✅ (literal-only) |
| 174 | `No open PRs.${errors.length ? ... App.escapeHtml(errors.join("; ")) ...}` | ✅ |
| 315 | static "Loading PR detail…" | ✅ |
| 323 | `${App.escapeHtml(err.message || String(err))}` | ✅ |
| 348 | `<a class="muted" href="${c.url}" ... target="_blank" rel="noopener">` — `c.url` from GH API | ⚠ DEFENSE-IN-DEPTH (trust boundary outside this code; could harbor `javascript:` if API ever returned attacker-controlled URL) |
| 373 | `${headerLines}` / `${bodyExcerpt}` / `${checks}` / `${reviews}` — each is pre-escaped via `App.escapeHtml` upstream | ✅ |

The trust-boundary concern at `prs.html:348` is the same shape as `portal_popout.js:295` (iframe src) — both interpolate a server-supplied URL straight into an attribute. Tier 3 addresses both with a single `safeUrl()` helper.

## Tier 2 verdict

- Auth: ✅ everywhere
- OpenAPI: ✅ all 10 endpoints registered
- XSS sinks: 1 FAIL on `sports.html:1111`, 2 DEFENSE-IN-DEPTH (`sports.html:757` numeric, `prs.html:348` URL attribute)

The new surface is clean except for the same anti-pattern Tier 3 catches at the infra-JS layer. Bundle `sports.html:1111` + `prs.html:348` into the Tier 3 PR.
