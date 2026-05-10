# Plan: CI cleanup → boundary refactor Phase 1 → G1-G7 IBKR → Festina shadow stats → boundary Phase 2

**Date:** 2026-05-10
**Status:** awaiting operator approval (plan mode)

## Context

Seven open PRs (#8–#14) all blocked by CI failures that turn out to be pre-existing on `main`. Investigation surfaced three additional load-bearing items:

1. The IBKR options Greeks pipeline (`9edd7051`) ingests data but writes nothing into `positions_ledger` — three compounding blockers, all in the writer path (F1 audit, PR #13)
2. Both Alpaca options (PR #9) and IBKR options gaps are the **same architectural defect**: each `MarketClient.get_positions()` and each `Reconciler` is independently responsible for tagging domain/asset_class on Position objects, and they keep forgetting
3. `festina_composite_stats` and `festina_source_stats` tables on gmk are empty despite 5 weekly Festina runs since 2026-04-19 — diagnosed as **a missing systemd timer**, not a code bug (`backtest-composite --persist` CLI command exists but no `.service`/`.timer` ever fires it)

The intended outcome is to ship five focused PRs in a sequence where each one strengthens the foundation the next one builds on, then re-validate Equities v7 IC=0.139 once the Festina shadow stats are flowing.

## Sequence rationale (one optimization vs. user's stated order)

User said: **CI → G1-G7 → boundary refactor + Festina shadow stats**.

Recommend: **CI → boundary refactor Phase 1 → G1-G7 → Festina shadow stats → boundary refactor Phase 2.**

Reason: boundary Phase 1 is a non-breaking *additive* change (add `asset_class: str | None = None` to `Position`). Doing it BEFORE G1-G7 means G2 ("parse_position_data tags domain/asset_class") just sets a typed field rather than piping through `extras`. Both are small and independent, but ordering Phase 1 first prevents G1-G7 from being a temporary kludge that boundary Phase 2 has to refactor away. **Phase 2 stays after G1-G7 as the user specified** — it's the breaking change that forces all 16 call sites to provide `domain`, and we want to know G1-G7's call sites are present before flipping the assertion.

If operator wants the literal stated order instead, the only consequence is G1-G7 ships with `extras={"asset_class": ...}` for one PR cycle, then gets cleaned up in the boundary refactor.

---

## Stream 1 — CI cleanup (unblocks all PRs)

**Branches:** `fix/ci-typecheck-and-deps`, `fix/ci-crypto-test-assertions`

### PR A — Mypy + ib_async dep (~45 min)

**File:** `pyproject.toml`
- Add `"sibyl[ibkr]"` to the `dev` extra (currently only `sibyl[nfl]`). One line.

**Files (mypy):**
- `src/sibyl/monitoring/ibkr_connectivity.py:199` — `cast(dict[str, Any], json.loads(...))`
- `src/sibyl/monitoring/opportunities/nfl.py:325`, `mlb.py:476`, `mlb.py:494`, `nhl.py:515`, `nhl.py:540` — return path hits `meta.raw_id` typed `Any`. Add `assert isinstance(meta.raw_id, str)` immediately before each return, OR `cast(str, meta.raw_id)`. Prefer the assert form for runtime safety.
- `src/sibyl/cli/factory.py:2903` — narrow return type with `cast(bool, ...)` (logic is correct, mypy is over-eager).

**Verification:**
```bash
uv run mypy src/sibyl/monitoring/ src/sibyl/cli/factory.py
uv run pytest tests/unit/exchanges/ibkr/test_options.py -o "addopts=" -q
```

### PR B — Crypto macro test assertion update (~45 min)

The Sibyl ingest service now fetches 19+ FRED series (verified in gmk journal at `14:04:29` today: VIXCLS, DTWEXBGS, DGS10, DGS2, DFF, T10Y2Y, WALCL, M2SL, BAMLH0A0HYM2, CPIAUCSL, PAYEMS, GDPC1, UNRATE, PCE, ICSA, CCSA, MANEMP, IPMAN, T10YIE, T5YIFR). Tests still assert ==9 from Feb. CoinMetrics dropped `NVTAdj`.

**Files:**
- `tests/unit/domains/crypto/test_price_service.py:340` — change `== 9` to `== len(MACRO_SERIES)` (parameterize so it survives the next expansion)
- `tests/unit/domains/crypto/test_c1_pipeline_fixes.py:618` — same fix
- `tests/unit/domains/crypto/test_phase1_data_foundation.py:121-122` — delete the `"NVTAdj" in COINMETRICS_METRICS` assertion (metric was removed)
- `tests/unit/domains/crypto/data/test_macro_fetcher.py:69` — update mock + expected set to current `MACRO_SERIES`

**Reuse:** Import `from sibyl.domains.crypto.data.macro_fetcher import MACRO_SERIES` and assert against it dynamically — never hardcode counts again.

**Verification:**
```bash
uv run pytest tests/unit/domains/crypto/ -o "addopts=" -q
```

### PR C — Re-run CI on PRs #8–#14

Once A + B merge to main, CI on the 7 open PRs goes green automatically (no rebase needed because none of them touched these files). Just trigger a re-run via gh.

**Estimate:** A + B + verify = ~2 hours total. Two reviewable PRs.

---

## Stream 2 — Boundary refactor Phase 1 (non-breaking)

**Branch:** `feat/position-asset-class-field`

**Goal:** add `asset_class` to the canonical `Position` dataclass so G1-G7 (next stream) can set a typed field instead of stuffing into `extras`.

**Critical files:**
- `src/sibyl/markets/base.py:185` — add `asset_class: str | None = None` after the existing `domain` field. Pure addition, no breakage.
- `src/sibyl/positions/ledger.py` — accept optional `asset_class` in `upsert()` kwargs and write to a new `asset_class` column (or to `extras["asset_class"]` if column doesn't exist; check the migration). New migration likely needed: `migrations/versions/01X_add_asset_class_to_positions_ledger.py`.

**Per-exchange tagging** (only changes call-sites that already produce Positions; no schema migrations downstream):
- `src/sibyl/exchanges/alpaca/client.py:529` — already sets `asset_class` on the Alpaca-native schema (PR #9); now wire through to the canonical Position.
- `src/sibyl/exchanges/public/schemas.py:244`, `kraken/schemas.py:140`, `polymarket/schemas.py:215`, `kalshi/schemas.py:233` — set `asset_class` to `"us_equity"` / `"crypto"` / `"binary"` etc. as appropriate. IBKR (`schemas.py:214`) gets handled in Stream 3.
- `src/sibyl/markets/paper_client.py:522` — pass through whatever asset_class the underlying client used.

**Reuse:**
- The `_alpaca_asset_class_to_domain()` helper from PR #9 (`src/sibyl/exchanges/alpaca/client.py`) is the pattern; per-exchange equivalents follow the same shape.

**Tests:**
- `tests/unit/markets/test_base.py` — add 2-3 tests confirming Position accepts asset_class and defaults to None.
- Per-exchange tests: extend the existing pattern from `tests/unit/exchanges/alpaca/test_client.py` (PR #9 added 7 new tests; mirror that for Public/Kraken/Polymarket/Kalshi).

**Verification:**
```bash
uv run pytest tests/unit/markets/ tests/unit/exchanges/ tests/unit/positions/ -o "addopts=" -q
```

**Estimate:** ~2 hours, ~70 LOC, 8-10 files, 1 PR, no risk (purely additive).

---

## Stream 3 — G1-G7 IBKR options ledger (closes F1)

**Branch:** `feat/ibkr-options-ledger`

**Audit doc:** `docs/audits/2026-05-10-ibkr-options-ledger-gap.md` (PR #13)

**Critical files & sequence:**
1. **G1** — `src/sibyl/positions/ledger.py:49` — add `"ibkr"` to `VALID_BROKERS`. 1 line.
2. **G1 test** — `tests/unit/positions/test_ledger.py:161` — flip the negative test to positive.
3. **G2** — `src/sibyl/exchanges/ibkr/schemas.py:214` (`parse_position_data`) — set `domain` and `asset_class` from the IB contract type (STK→equities/us_equity, OPT→options/us_option, FUT→futures/future). Stream 2 added the field; this just sets it. ~15 lines.
4. **G7** — `src/sibyl/exchanges/ibkr/<file with _lookup_position_multiplier>` — return `100` for OPT (not `1`). **Load-bearing for P&L correctness.** ~10 lines.
5. **G3** — `src/sibyl/positions/reconcilers/ibkr.py` (NEW) — mirror `alpaca.py`. ~130 lines.
6. **G4** — `src/sibyl/positions/reconcilers/__init__.py` — register IbkrReconciler.
7. **G5** — `scripts/positions_reconcile.py` — instantiate IbkrReconciler in the runner. ~3 lines.
8. **G6** — `tests/unit/positions/test_reconcilers/test_ibkr.py` (NEW) — mirror `test_alpaca.py` plus three domain-tagging cases (STK/OPT/FUT) and one multiplier=100 test. ~150 lines.

**Reuse:**
- `src/sibyl/positions/reconcilers/alpaca.py` — structural template (post-PR #9 it correctly reads `pos.domain`).
- `tests/unit/positions/test_reconcilers/test_alpaca.py` — test pattern.
- `src/sibyl/positions/reconcilers/base.py` — the base class.

**Verification:**
```bash
uv run pytest tests/unit/positions/test_reconcilers/test_ibkr.py tests/unit/positions/test_ledger.py -o "addopts=" -q
# Then on gmk against paper Gateway:
ssh gmk 'cd /home/sibyl/sibyl && .venv/bin/python scripts/positions_reconcile.py'
ssh gmk 'curl -s http://localhost:8271/api/portal/positions/ledger?account=paper:ibkr | jq ".[] | .domain" | sort | uniq -c'
# Expect: rows for both equities and options
```

**Estimate:** ~310 LOC, 7 file changes (5 edits + 2 new), half-day, complexity 2/5, single PR.

---

## Stream 4 — Festina shadow stats (parallel with Stream 3, independent)

**Branch:** `fix/festina-composite-backfill-timer`

**Diagnosis:** `sibyl festina backtest-composite --persist` CLI command exists at `src/sibyl/cli/festina_cli.py:308-414` and writes to `festina_composite_stats` correctly via `FestinaRunRepository.upsert_composite_stats()`. **No systemd timer ever fires it.** Source-stats path uses `sibyl-festina-backfill.timer` (Tue 02:00) but composite-stats has no equivalent.

**Critical files (NEW):**
- `deploy/systemd/sibyl-festina-composite-backfill.service`
- `deploy/systemd/sibyl-festina-composite-backfill.timer`

**Service template:**
```ini
[Unit]
Description=Sibyl Festina composite IC backtest — per-run cohort metrics
After=sibyl-festina-run.service
Wants=network-online.target postgresql.service

[Service]
Type=oneshot
EnvironmentFile=/etc/sibyl/env
WorkingDirectory=/home/sibyl/sibyl
ExecStart=/bin/bash -c 'END=$(date -u +%%Y-%%m-%%d); START=$(date -u -d "120 days ago" +%%Y-%%m-%%d); /home/sibyl/sibyl/.venv/bin/sibyl festina backtest-composite --start "$START" --end "$END" --horizon-days 90 --benchmark SPY --persist'
TimeoutStartSec=900
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=default.target
```

**Timer:** daily 03:30 UTC with `Persistent=true` and `RandomizedDelaySec=300`.

**Verification BEFORE deploy** (this is the open question the agent didn't fully resolve):
```bash
# (a) Confirm source_stats really is empty too — agent inferred from M5 audit, didn't directly verify
ssh gmk 'docker exec sibyl-db-1 psql -U sibyl -d sibyl -c "SELECT count(*) FROM festina_source_stats;"'
ssh gmk 'docker exec sibyl-db-1 psql -U sibyl -d sibyl -c "SELECT count(*) FROM festina_composite_stats;"'

# (b) Confirm sibyl-festina-backfill.timer is actually running and not failing
ssh gmk 'systemctl --user status sibyl-festina-backfill.timer'
ssh gmk 'journalctl --user -u sibyl-festina-backfill.service --since "1 month ago" | tail -50'
```

If source_stats is also empty AND the backfill timer is failing, that's a second bug to fix — likely in the same PR. The agent's diagnosis assumes only the composite timer is missing; verify before scoping.

**Manual smoke (one-shot before timer goes live):**
```bash
ssh gmk 'cd /home/sibyl/sibyl && .venv/bin/sibyl festina backtest-composite --start "2026-04-19" --end "2026-05-10" --horizon-days 90 --benchmark SPY --persist'
ssh gmk 'docker exec sibyl-db-1 psql -U sibyl -d sibyl -c "SELECT count(*), max(run_at) FROM festina_composite_stats;"'
```

**Estimate:** ~50 LOC YAML + verification commands, 2 new files, 1 PR, ~1 hour including gmk verification.

---

## Stream 5 — Boundary refactor Phase 2 (breaking)

**Branch:** `refactor/position-domain-required`

**Run AFTER Streams 1-4 are merged** so all 16 Position construction sites are present and known-good before the assertion flips.

**Critical files:**
- `src/sibyl/markets/base.py:185` — change `domain: str = ""` to `domain: str` (no default). Will break every call site that omits it.
- `src/sibyl/positions/ledger.py` — add `VALID_DOMAINS = frozenset({"nfl", "crypto", "economics", "mlb", "nhl", "weather", "equities", "options", "futures"})` near `VALID_BROKERS:49`. Enforce in `upsert()` mirroring the existing broker check at line 163-164.
- All 16 Position construction sites (per the agent's inventory; see `docs/audits/2026-05-10-ibkr-options-ledger-gap.md` and the boundary investigation result archived in this plan's Phase 1 artifacts).
- Tests: every `Position(...)` mock that didn't pass `domain` will fail. ~15 tests touched.

**Reuse:**
- `VALID_BROKERS` enforcement at `src/sibyl/positions/ledger.py:163-164` is the exact pattern.
- `src/sibyl/cli/__init__.py:99` already has the canonical `VALID_DOMAINS` tuple — promote it to a shared constant.

**Verification:**
```bash
uv run mypy src/sibyl/markets/base.py
uv run pytest tests/ -o "addopts=" -q   # Full suite must pass — this is the breaking change
```

**Estimate:** ~100 LOC across ~20 files, 1 PR, half-day. Risk: medium, but errors are loud and obvious because mypy + tests catch every missing `domain=...` immediately.

---

## End-to-end verification (after all five streams merge)

```bash
# 1. CI green on every PR
gh pr list --state open --json number,statusCheckRollup --jq '.[] | "\(.number): \([.statusCheckRollup[]? | .conclusion] | unique | join(\",\"))"'

# 2. IBKR options visible in ledger
curl -s https://sibyl.oldham.io/api/portal/positions/ledger | jq '[.[] | select(.broker=="ibkr") | .domain] | group_by(.) | map({domain: .[0], count: length})'

# 3. Festina shadow stats populating
ssh gmk 'docker exec sibyl-db-1 psql -U sibyl -d sibyl -c "SELECT run_at, horizon_days, rank_ic, hit_rate FROM festina_composite_stats ORDER BY run_at DESC LIMIT 10;"'

# 4. Position boundary refactor enforced
uv run python -c "from sibyl.markets.base import Position; from sibyl.markets.base import Side; Position('TEST', Side.BUY, 1, 100)"
# Expect: TypeError on missing 'domain' kwarg

# 5. v7 IC reproduction (the original strategic question — runs once Festina stats are flowing)
ssh gmk 'cd /home/sibyl/sibyl && time .venv/bin/bash scripts/retrain_equities_taskflow.sh'
# Expect: IC ≥ 0.111 (within 20% of 0.139). If <0.08 → halt Festina, reopen ADR.
```

---

## TODO list (operator-visible)

- [ ] **PR A** — fix(ci): mypy ignores + add sibyl[ibkr] to dev extra
- [ ] **PR B** — fix(ci): update crypto macro test assertions to match expanded MACRO_SERIES
- [ ] **PR C** — re-trigger CI on PRs #8-#14 (no rebase needed)
- [ ] **Stream 2 PR** — feat(markets): add `asset_class` field to canonical Position dataclass
- [ ] **Stream 3 PR** — feat(ibkr): IbkrReconciler + OPT multiplier=100 + VALID_BROKERS update (G1-G7)
- [ ] **Stream 4 PR** — fix(festina): missing composite-backfill systemd timer (verify source_stats first)
- [ ] **Stream 5 PR** — refactor(markets): make Position.domain required + add VALID_DOMAINS allowlist
- [ ] **Verification** — run the 5-step verification above after all PRs merge
- [ ] **Final** — `scripts/retrain_equities_taskflow.sh` on gmk to close the M5 strategic question

## Risk register

1. **Stream 5 breaks paper trading** if `PaperMarketClient` (`src/sibyl/markets/paper_client.py:522`) doesn't get its constructor argument plumbed correctly. Mitigation: mypy will catch it at refactor time; paper-trader tests will fail loudly.
2. **Stream 4 may not be the only Festina bug** — if `festina_source_stats` is also empty, the `sibyl-festina-backfill.timer` is failing too. The verification step BEFORE building the new timer catches this. **Do not skip the verification.**
3. **Stream 2 schema migration** — if `positions_ledger` doesn't have an `asset_class` column today, we need a migration. Existing fix path (PR #9) writes asset_class via `extras` JSONB — we can keep that pattern in Phase 1 and add a real column in Phase 2 alongside the boundary tightening.
4. **G7 multiplier bug latent on main** — `_lookup_position_multiplier` returns 1 for OPT TODAY. It only matters once IBKR options reach the ledger (which is what G3-G5 enable). Fixing G7 in the same PR is correct sequencing; do NOT split.
5. **Re-running CI on PRs #8-#14 after main is fixed** — if any of them merged in the meantime, ignore. If main moved enough that they need rebase, rebase only.

---

## Adjacent verification work (parallel to main plan, while Ultraplan refines)

This section is APPENDED, not part of Ultraplan's stream refinements. Two read-only tasks the operator approved (`c`) to run in parallel while the main plan is being refined remotely. Neither touches any of the five streams above; both close adjacent open questions surfaced earlier in the session.

### Task V1 — Reproduce v7 IC=0.139 against current source (gmk)

**Goal:** answer the M5 strategic question (PR #14) with a single number, before the main plan even starts. If IC ≥ 0.111 the Festina pivot foundation stays sound; if < 0.08, Stream 5 (Phase 2 boundary refactor) becomes moot because we'd halt Festina and reopen ADR-002 first.

**Procedure:**
```bash
ssh gmk 'cd /home/sibyl/sibyl && time bash scripts/retrain_equities_taskflow.sh 2>&1 | tail -100'
```

**Expected outputs to capture:**
- The new IC number (compare to 0.139 baseline)
- IC IR, hit rate, PBO if printed
- `models/registry.json` may get a new entry — note what it lands as (`status=experimental` until operator approves promotion)

**Decision tree on the IC number:**
| IC range | Action |
|---|---|
| ≥ 0.111 (within 20% of 0.139) | Pivot stays. Proceed with main plan as written. |
| 0.08 – 0.111 | Pivot weakens but doesn't break. Add a "v7 alpha is degrading" lesson and proceed cautiously. |
| < 0.08 | **Halt main plan.** Festina shadow stats fix (Stream 4) becomes moot if we're halting Festina. Open ADR-005 reopening the strategic frame. |

**Estimate:** ~30 min wall clock on gmk's hardware. Read-only (script writes a model artifact + registry row, but doesn't touch live trading or production routing).

### Task V2 — Branch hygiene inventory (read-only)

**Goal:** produce a sign-off-able list of dangling branches before any destructive deletes. There are 24 `worktree-agent-*` branches accumulated across sessions plus one orphan (`feat/routine-21-settlement-health` that never had a PR — the actual PR #12 lives on `feat/routine-21-stream-health`).

**Procedure:**
```bash
git worktree list
git branch -a
git for-each-ref --format='%(refname:short) %(committerdate:relative) %(subject)' refs/heads/worktree-agent-* | sort
```

**Output to operator:** a categorized list:
- **SAFE TO DELETE** — `worktree-agent-*` branches whose worktree is gone AND whose commits are reachable from `main` or an open PR
- **NEEDS REVIEW** — branches with commits not reachable from any other ref (potential lost work)
- **ACTIVE** — worktrees still on disk (don't touch)
- **OPHRAN** — `feat/routine-21-settlement-health` (commit `4ed14a12` is preserved on `feat/routine-21-stream-health` / PR #12 — safe to delete remote + local)

**No deletes happen in V2.** The output goes to the operator for explicit per-branch sign-off, then a separate (post-plan-approval) cleanup happens.

**Estimate:** ~5 min, all read-only `git` commands.

### Sequencing within this section

V1 and V2 are independent — kick V1 in the background (it's the long-pole at 30 min), do V2 immediately, report V2 results, then wait for V1 to land.

### What this section does NOT do

- Does not commit code
- Does not delete branches
- Does not retrigger CI
- Does not modify the five streams above
- Does not block the main plan — operator can approve main plan separately
