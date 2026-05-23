# Tier 3 — XSS Pattern Re-Sweep on Infrastructure JS + New Pages

PR #302 (AU-2) wrapped `${err}` / `${msg}` in 27 page-file `innerHTML` sites. The same anti-pattern survived in three infra-JS sites and three new-surface page sites because the audit's search idiom was name-based, not shape-based.

This pass fixes the five genuine sinks **and ships a static linter** so the recurrence is structurally blocked.

## Sinks fixed (5)

| File:line | Before | After |
|---|---|---|
| `static/portal/js/portal.js:77` | `Loading ${page}…` | `Loading ${this.escapeHtml(String(page))}…` |
| `static/portal/js/portal_popout.js:295` | `<iframe src="${item.url}" ...>` | `<iframe src="${App.escapeHtml(safeUrl)}" ...>` where `safeUrl` rejects non-`http(s)` schemes |
| `static/portal/pages/sports.html:1111` | `<strong>${humanStatus(dom.status, ...).toUpperCase()}</strong>` | wrapped with `App.escapeHtml(...)` |
| `static/portal/pages/sports.html:926` | `<span class="ctype-tag">${op.event_type.replace(/_/g, " ")}</span>` | wrapped with `App.escapeHtml(String(op.event_type || "").replace(...))` |
| `static/portal/pages/live.html:190` | `last error: ${data.last_error}` | wrapped with `App.escapeHtml(String(data.last_error))` |

`live.html:190` and `sports.html:926` were discovered by the linter during scope construction — they were not in the original 4th-pass Tier 3 plan but match the same bug class.

## Linter — `scripts/check_innerhtml_escapes.py`

**Scope** (intentionally narrow):

* `src/sibyl/monitoring/static/portal/pages/*.html` — every page fragment.
* `src/sibyl/monitoring/static/portal/js/portal.js` — route-fragment loader.
* `src/sibyl/monitoring/static/portal/js/portal_popout.js` — Grafana iframe writer.

Out of scope: `js/widgets/*.js` — widgets escape their inputs at the caller boundary; auditing them produced 40+ false positives without finding real bugs. If a widget ever starts accepting raw operator data, audit it page-by-page and graduate into scope.

**Detection**: for each `\.innerHTML\s*[+]?=\s*` followed by a backtick template literal (multi-line aware), every `${expr}` interpolation is classified against an allowlist:

* `App.escapeHtml(...)` / `escapeHtml(...)` / `safeClassName(...)`
* Literal number, literal string
* `.length` / `.size` accessor (Number)
* `expr ?? N` / `expr || N` / `expr || "literal"` / `expr || \`literal\`` fallbacks
* Conditional with both branches literal strings (or literal templates)
* Truncated-prefix heuristic: any expression containing `escapeHtml(` substring (catches `${cond ? \`...${escapeHtml(x)}\` : ""}` patterns where the regex truncates at the first `}`)
* `.map(...).join(...)` chain (pre-built escaped fragment array, the `renderRow` idiom)
* Short-name numeric locals: `W`, `H`, `i`, `j`, `idx`, `count`, `n`, etc.

**Baseline** (`scripts/check_innerhtml_escapes.baseline.txt`): 18 pre-existing sinks audited safe-by-construction. Each grandfathered entry is `<file>::<expr-text>`. The baseline freezes the *set* of safe-by-construction sinks; new sinks fail CI.

**Maintenance**: when adding a sink that's safe-by-construction (e.g. interpolating a pre-built fragment), wrap with `App.escapeHtml(...)` if cheap, otherwise rerun `scripts/check_innerhtml_escapes.py --write-baseline` and review the diff — the new entry must have a one-line justification in the PR body.

## CI wiring (operator step after merge)

The GitHub App posting this PR can't modify `.github/workflows/*` files, so the operator must paste this stanza into `.github/workflows/test.yml` immediately after `Test-time API drift lint` (~line 105):

```yaml
- name: Portal innerHTML escape lint
  # Catches the recurring ``${err}``-style anti-pattern (PRs #141 /
  # #302) where an interpolation lands in innerHTML without going
  # through App.escapeHtml(). Scoped to pages/*.html plus the two
  # infra-JS files the 2026-05-22 audit (5th-pass) flagged. A
  # baseline file grandfathers the 18 sinks audited safe-by-
  # construction; new sinks fail.
  run: uv run python scripts/check_innerhtml_escapes.py
```

The linter exits 0 against current main; the stanza is purely additive. Until the operator wires it in, the linter remains a local + pre-push tool. The unit tests still run in CI (they're under `tests/unit/scripts/`).

## Unit tests

`tests/unit/scripts/test_check_innerhtml_escapes.py` covers:
* End-to-end smoke: linter exits 0 on main.
* Allowlist classifier: 22 parametrized cases (15 safe / 7 unsafe).
* Baseline round-trip: write-then-no-args reports zero new findings.

## Linter findings inventory at audit close

```
$ python3 scripts/check_innerhtml_escapes.py
check_innerhtml_escapes: 18 in-scope sink(s), all grandfathered (18 baseline entries).
```

The 18 baseline entries are pre-built fragments (`headerLines`, `bodyExcerpt`, `tiles`, `segments`, `logTail`, `ageString(...)`), local-computed strings (`dotColor`, `state`, `accounts`, `svc`, etc.), and provably-Number values (`u.exit_code`, `res.status`). Each is documented in the baseline file by file + expression.

## Pattern observation

This is the **5th recurrence** of the write-path-only-fix anti-pattern called out in the 4th-pass audit:
1. PR #71 wrote `sibyl_events` but didn't add the read path (caught by 2026-05-14 audit)
2. PR #78 added 9 AuditTrail event types but only 3 had read sites (caught by 2026-05-13 audit)
3. PR #80 fixed canary freshness writes but not the panel read (caught by 2026-05-14 audit)
4. PR #123 fixed halt-panel surfacing but not the underlying re-trip loop (caught by 2026-05-21 audit)
5. PR #302 fixed `${err}` page sinks but not infra-JS or `${page}` / `${item.url}` patterns (caught by this audit)

The structural answer to #1-#3 was `scripts/check_observability_pairs.py` (PR #140). The structural answer to #5 is `scripts/check_innerhtml_escapes.py` (this audit). #4 remains operator-side (TOML opt-in for `reconciliation_auto_fix`) and is tracked as Tier 1.5 OPEN.
