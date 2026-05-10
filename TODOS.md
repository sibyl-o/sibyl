# TODOS

Operator-visible todo list. Update by checking off items as they ship, not by deleting (preserves the audit trail). Add new items with a date and a link to where they came from.

---

## Open — Session 2026-05-10 closeout (8-stream PR campaign)

Captured by `docs/SESSION_LOG.md` "8-Stream Closeout — 2026-05-10" + PR #26 + Serena `handoff/session_handoff.md` + auto-memory `project_session_closeout_2026-05-10.md`.

- [ ] **gmk reconciliation strategy** — gmk's main has 33 unique commits parallel to origin/main from the OTHER session ("Plan 1" via OpenClaw / Telegram bot). Recommended: reset gmk's main to origin/main + cherry-pick 5 unique-non-duplicate commits (`cac5f760` model artifacts, `5034594a` CryptoTournament baseline, `03e65baf` EtherscanFetcher, `2f4480d1` per-domain freshness rollup, `4c1e91b4` per-challenger model_id filter). Auto-resolves the persist bug + installs Stream 6 composite-backfill timer.
- [ ] **Apply `gmk-revalidations-persist-fix.patch`** standalone if you opt against full reconciliation. File at `.claude/handoff/2026-05-10/gmk-revalidations-persist-fix.patch`. End-to-end validated 2026-05-10 19:26 UTC by writing row id=1 to gmk's `model_revalidations`.
- [ ] **Stream 8 go/no-go** — `Position.domain required` boundary refactor (124+ Position constructor sites + ~108 test patches). The reconciled plan called it OPTIONAL. Defer until a specific bug warrants the tightening, OR ship as a discrete day-of-work refactor.
- [ ] **Branch hygiene cleanup** — 24 dangling `worktree-agent-*` branches (local) + 1 orphan `feat/routine-21-settlement-health` (local + origin). Full SAFE_TO_DELETE inventory captured in earlier session. Cleanup commands ready, awaits destructive-action sign-off.
- [ ] **V1 retrain drift audit** — fresh equities_v9_20260510 retrain showed IR -30% (1.056 → 0.734) and hit -21pp (89.9% → 71%) vs v7 baseline, plus 370 features pruned for high NaN including core fundamentals (`fcf_yield`, `dividend_yield`, `book_value_per_share`, `earnings_surprise_avg`). Most likely FMP/UW data freshness issue, not actual alpha decay. Worth a separate investigation.

---

## Conventions

- Source of new items: every session-closeout PR adds a section here with backlinks to the SESSION_LOG entry + auto-memory note that captured the context. The next session reads TODO bullets and dives back into the source docs as needed.
- One-glance scannable: each bullet is one operator action with enough context to know "what does shipping this look like". Detail lives in the linked sources, not here.
- Preserve audit trail: when a TODO ships, mark it `[x]` and add a `→ shipped via PR #N` annotation, don't delete. Move to the bottom under `Closed` after a few sessions if the file gets long.

---

## Closed

(none yet)
