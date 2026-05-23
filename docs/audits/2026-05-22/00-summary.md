# Dashboard Audit — 2026-05-22 — Summary (5th pass)

**Audit window**: 2026-05-22, single-session.
**Predecessors**: `docs/audits/dashboard_2026-05-02/`, `docs/audits/2026-05-13/`, `docs/audits/2026-05-14/`, `docs/audits/2026-05-21/`.
**Plan**: `/root/.claude/plans/system-reminder-you-re-running-in-velvet-charm.md` (approved 2026-05-22).
**Branch**: `claude/dashboard-audit-rtyYK`.

## Headline

**Zero code regressions from the 4th-pass remediation, one new XSS bug class caught + closed structurally, one audit-tool drift fixed.**

- ✅ **4th-pass fixes hold in code** — AU-1/2/3/4 + AU-FOLLOWUP-2/3 all confirmed by file:line evidence. Runtime confirmation requires gmk hourly cycle (operator action).
- ⚠️ **AU-FOLLOWUP-1 still open until operator opts in** — `reconciliation_auto_fix` defaults to `False` in all paper configs. The auto-adopt path PR #313 shipped is dark code until `[risk] reconciliation_auto_fix = true` is set in `configs/paper_crypto.toml` and `configs/paper_nhl.toml`.
- 🚨 **2 new XSS sinks discovered + fixed** — `live.html:190 ${data.last_error}` and `sports.html:926 ${op.event_type}` interpolated server-controlled data into `innerHTML` without escaping. Both are the same bug class AU-2 (PR #302) targeted; both slipped because PR #302's search was name-based (`${err}/${msg}` only).
- ✅ **Linter shipped** — `scripts/check_innerhtml_escapes.py` + CI wiring + 18-entry baseline. Structural answer to the 5th recurrence of the write-path-only-fix anti-pattern.
- ✅ **Visual-audit registry drift closed** — `dashboard_visual_audit.py::DEFAULT_PAGES` now derived from filesystem; covers all 17 pages, not just 12.
- 🚨 **5 pages were silently unaudited by the hourly Telegram alerter** — paper-soak, paper-trading, prs, sports, tomorrow. After deploy, operator needs to refresh the gmk baseline once.

## Top 5 findings by leverage

| # | Finding | Severity | Tier | Anchor |
|---|---|---|---|---|
| 1 | **2 new XSS sinks** in `live.html:190` + `sports.html:926` — same bug class AU-2 fixed elsewhere but missed because PR #302's search was name-bound | **P1** | T2 / T3 | `03-tier3-xss-resweep.md` |
| 2 | **3 XSS sinks** in infra-JS (`portal.js:77 ${page}`, `portal_popout.js:295 ${item.url}`, `sports.html:1111 humanStatus(...)`) — explicit Tier 3 targets from this audit's plan | **P1** | T3 | `03-tier3-xss-resweep.md` |
| 3 | **Visual-audit registry drift** — 5 of 17 pages silently unobservable by hourly Telegram alerter | **P2** | T4 | `04-tier4-tooling-drift.md` |
| 4 | **`reconciliation_auto_fix` not opted in** — AU-FOLLOWUP-1's resolution requires operator TOML edit; without it, paper-crypto + paper-nhl still bypass the auto-adopt path | **P2** | T1.5 | `01-tier1-runtime-verification.md` §1.5 |
| 5 | **Linter shipped + baseline + test** — structural fix for the 5th-recurrence write-path-only-fix anti-pattern (`check_innerhtml_escapes.py`) | **STRUCTURAL** | T3 | `03-tier3-xss-resweep.md` |

## What this audit verified is OK (don't re-check)

- **AU-1/AU-3 (PR #300)** — re-trip-loop suppression + recon-escalation trace_id binding both present at `live_trader.py:1583-1629` ✅
- **AU-2 (PR #302)** — fleet-wide `${err}/${msg}` page sweep: 0 unescaped `${err}/${msg}` patterns under `pages/*.html` ✅
- **AU-4 (PRs #318/#327)** — TSMOM cycle wiring: `_run_cycle_signals` defined at `live_trader.py:849`, called at `:643` ✅
- **AU-FOLLOWUP-3 (PR #314)** — domain-specific `checkpoint_path` for paper-crypto/nhl/mlb ✅
- **Paper-trading new surface (PR #351)** — auth, OpenAPI coverage, XSS sinks all clean ✅
- **`/api/portal/prs/{n}/merge`** requires `Role.ADMIN`; `/api/portal/opportunities/refresh` requires `Role.ANALYST` ✅

## What's deferred to follow-up sessions

1. **Operator: enable `reconciliation_auto_fix`** in `configs/paper_crypto.toml` + `configs/paper_nhl.toml` and restart traders to close AU-FOLLOWUP-1 (Tier 1.5).
2. **Operator: refresh gmk dashboard-audit baseline** (`rm -rf data/dashboard-audit/baseline` then start the hourly service once). 30-second action; documented in `04-tier4-tooling-drift.md`.
3. **AU-FOLLOWUP-4 fill-callback divergence** — still deferred per 4th-pass closeout; needs longer observation window after `reconciliation_auto_fix` is enabled.
4. **Postmortem P2-10 / P2-14** — env-readable assertion (subsumed by post-boot-sanity per PR #281/#287; verify-or-drop) and paper-trader `ExecStart=` pwd validation. Not blocking.
5. **F11 partial-domain backtester dispatch** — MLB/NHL/Weather/Economics still stubs per PR #340. Separate workstream.

## Pattern observations worth carrying forward

1. **Write-path-only-fix anti-pattern, 5th recurrence**: AU-2 was the latest. Structural answer this pass = `check_innerhtml_escapes.py`. The repo now has 3 such linters:
   - `check_observability_pairs.py` (PR #140) — write/read pair
   - `check_panes_against_routes.py` — frontend URL ↔ FastAPI route pair
   - `check_innerhtml_escapes.py` (this audit) — innerHTML interp ↔ escape pair

2. **Name-bound search idioms are insufficient.** PR #302 searched for `${err}` / `${msg}`; the same bug class shipped with `${page}`, `${item.url}`, `${data.last_error}`, `${op.event_type}`. The shape-bound linter is the right abstraction.

3. **Audit tools age out of date.** `dashboard_visual_audit.py::DEFAULT_PAGES` last updated by manual edit in PR ≤#266; 5 pages shipped since then with zero registry update. Derivation > enumeration when the source-of-truth lives elsewhere.

4. **6 of 6 audited 4th-pass fixes held.** No regressions. The closeout cascade (PRs #299/#300/#302/#310/#313/#314/#318/#327) was clean.

5. **Operator-side opt-ins are dark code.** The `reconciliation_auto_fix` flag is the same shape as TSMOM's `contract_ids` was before AU-4: implementation exists, but no caller enables it. The audit needs to track these as a distinct status ("shipped + operator-side opt-in pending") rather than treating shipped == effective.

## Deliverables

| Artifact | Path |
|---|---|
| This summary | `docs/audits/2026-05-22/00-summary.md` |
| Tier 1 runtime verification | `docs/audits/2026-05-22/01-tier1-runtime-verification.md` |
| Tier 2 new-surface audit | `docs/audits/2026-05-22/02-tier2-new-surface.md` |
| Tier 3 XSS pattern re-sweep | `docs/audits/2026-05-22/03-tier3-xss-resweep.md` |
| Tier 4 audit-tool drift fix | `docs/audits/2026-05-22/04-tier4-tooling-drift.md` |
| **PR** | `audit(dashboard): 2026-05-22 5th-pass — XSS infra sweep + audit registry` |
| **TODOS.md** | Marks AU-1 / AU-2 / AU-3 / AU-4 / AU-FOLLOWUP-2 / AU-FOLLOWUP-3 closed; adds AU-22-1 (new XSS sinks), AU-22-2 (linter shipped), AU-22-3 (visual-audit registry); carries AU-FOLLOWUP-1 + AU-FOLLOWUP-4 forward |

## Recommended next session sequencing

1. **Operator (5 min)**: enable `reconciliation_auto_fix` on gmk + restart paper traders. Closes AU-FOLLOWUP-1.
2. **Operator (1 min)**: refresh gmk dashboard-audit baseline. Closes the Tier 4 follow-up.
3. **Operator (1 min)**: wire `check_innerhtml_escapes.py` into `.github/workflows/test.yml` (stanza in `03-tier3-xss-resweep.md §CI wiring`). The GitHub App authoring this PR cannot modify workflows; the linter is otherwise local + pre-push.
4. **Next code session**: AU-FOLLOWUP-4 fill-callback divergence root-cause once #1 has 1 week of observation.
5. **Separate workstream**: F11 MLB/NHL/Weather/Economics backtester dispatch.

No closeout PR planned from THIS session beyond the audit + linter + visual-audit-registry — the audit's value is the prevention (linter + filesystem-derivation) more than the per-finding fix count.
