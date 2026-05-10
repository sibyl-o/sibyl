# IBKR Options → positions_ledger Gap Analysis (F1)

**Date:** 2026-05-10
**Trigger:** Strategic synthesis 2026-05-09 §4 F1 — *"Verify IBKR options Greeks pipeline writes to positions_ledger as `domain='options'`"*
**Read-only audit.** No code changed; this document scopes the work to close the loop.
**Reference commit:** `9edd7051 feat(ibkr): options chain enumeration + Greeks snapshot/streaming` (2026-05-09)

---

## 1. Executive Summary

**Does IBKR options visibility flow into `positions_ledger` today? **NO.** **

Commit `9edd7051` shipped a real ingest path for IBKR options chain enumeration and Greeks (snapshot + streaming), but the path stops at the `IBKRClient` surface. There is:

- **No `IbkrReconciler`** — the reconcilers/ package has alpaca / kalshi / paper / base only.
- **No persistence** for option contracts/Greeks — `get_option_chain()` returns a list, `get_option_greeks_snapshot()` returns a single dataclass, and the streaming subscription delivers via callback. None of the three writes to a database, IPC file, or in-memory cache shared across processes.
- **`IBKRClient.get_positions()` exists but does not tag options** — `parse_position_data()` ignores `secType` other than to pick a price converter, and never sets `Position.domain` or `Position.asset_class`. Even if a reconciler called it today, every IBKR position would arrive in the ledger with `domain=""`.
- **`"ibkr"` is not in `VALID_BROKERS`** — `src/sibyl/positions/ledger.py:49` would reject a write outright with `ValueError`.
- **No cron / systemd unit invokes an IBKR reconciler.** `scripts/positions_reconcile.py` and `deploy/claude-routines/crontab.txt:80` build only `paper`, `alpaca`, `kalshi`.
- **No tests anticipate an IBKR reconciler.** `tests/unit/positions/test_reconcilers/` has only `test_alpaca.py`, `test_kalshi.py`, `test_paper.py`. The two existing IBKR mentions in `tests/unit/positions/` are negative tests in `test_ledger.py` (`broker="ibkr"` *not* in VALID_BROKERS) and a string-literal in `test_trade_recorder.py`.

The gap mirrors the Alpaca options gap that A1/A2 in the strategic synthesis are tracking — but is *worse*, because Alpaca at least already has a reconciler writing equities. IBKR has zero rows reaching the ledger, equity OR option.

---

## 2. Inventory

### 2.1 Reconciler module
| File | Status |
|---|---|
| `src/sibyl/positions/reconcilers/__init__.py` | Exports AlpacaReconciler, KalshiReconciler, PaperStateReconciler. **No IBKR.** |
| `src/sibyl/positions/reconcilers/base.py` | ABC with `Reconciler.reconcile() -> ReconcilerResult`. Generic, reusable. |
| `src/sibyl/positions/reconcilers/alpaca.py` | 122 lines. Hardcodes `domain="equities"` (line 94). |
| `src/sibyl/positions/reconcilers/kalshi.py` | 152 lines. Classifies via prefix table → domain. |
| `src/sibyl/positions/reconcilers/paper.py` | 209 lines. |
| `src/sibyl/positions/reconcilers/ibkr.py` | **Missing.** |

### 2.2 IBKR client surface
`src/sibyl/exchanges/ibkr/client.py`:

- `get_positions()` (lines 350–377) — calls `ib.positions()` and routes through `parse_position_data()`. Distinguishes `ForecastEx` via `exchange == "FORECASTEX"` for cents conversion only. Looks up futures multiplier via `_lookup_position_multiplier()`. **Does not tag domain or asset_class on the returned `Position`.**
- `_lookup_position_multiplier()` (line 379) — branches on `secType == "FUT"`. Returns `1` for `OPT` (and equity, ForecastEx). The OCC standard 100-multiplier is silently elided — for an options position this means `unrealized_pnl_cents` would be 100× too small, the same class of bug ADR-003 §0 cited as the v0 hotfix precondition for futures.
- `get_option_chain()`, `get_option_greeks_snapshot()`, `subscribe_option_greeks()` (lines 691–746) — pass-throughs to `src/sibyl/exchanges/ibkr/options.py`. Greeks-data sinks live in the *caller* of these methods. No call site exists yet.

### 2.3 What `9edd7051` actually persists
`src/sibyl/exchanges/ibkr/options.py` (276 lines):

- `OptionExpiry` — frozen dataclass returned in-memory by `get_option_chain()`.
- `OptionGreeksSnapshot` — dataclass returned in-memory by `get_option_greeks_snapshot()`.
- `OptionSubscription` — handle whose `_cancel` callback is the only persistent state. The streaming callback is caller-supplied, so persistence depends on what the caller does with it.

**There is no caller**. Grepping for `get_option_chain`, `get_option_greeks_snapshot`, `subscribe_option_greeks` finds only the IBKRClient pass-throughs and the test file. No production module reads from these helpers, so nothing reaches a database, an IPC file, or even a long-lived in-process dict.

### 2.4 Position dataclass + ledger contract
`src/sibyl/markets/base.py:185` — `Position.domain: str = ""` (default empty).
`src/sibyl/markets/base.py:301-302` — `Contract.domain: str = ""`, `Contract.asset_class: str = "prediction_market"`.

`src/sibyl/positions/ledger.py:49`:
```
VALID_BROKERS = frozenset({"alpaca", "kalshi", "polymarket", "kraken", "bybit", "paper"})
```
**No `"ibkr"`.** Any reconciler attempt that called `ledger.upsert(broker="ibkr", ...)` would raise immediately. Migration 003 (positions_ledger creation) does not enforce broker at the SQL layer — the validation is Python-side, in `PositionsLedger.upsert()`.

### 2.5 Dashboard route
`src/sibyl/monitoring/portal_routes.py:1748`:

`/api/portal/positions/ledger` reads `PositionsLedger.snapshot(domain=, account=, open_only=)` and returns positions + summary. **It is domain-agnostic.** Any rows tagged `domain="options"` (or `"equities"` for IBKR equity) would render, and the summary's `by_domain` counter would tally them. The dashboard does NOT have to change for IBKR options to surface — just the writer side has to fill rows.

### 2.6 Cron + systemd
`deploy/claude-routines/crontab.txt:80`:
```
*/10 * * * *  ... scripts/positions_reconcile.py ...
```
The script currently builds three reconcilers (paper, alpaca, kalshi). **No `--include ibkr` option exists.**

`deploy/systemd/`:
- `sibyl-ibkr-connectivity.service` runs `python -m sibyl.monitoring.ibkr_connectivity` every 60s — health probe only, writes `/tmp/sibyl-ibkr-connectivity.json`. **No reconcile semantics.**
- No `sibyl-ibkr-reconcile.{service,timer}` exists.

### 2.7 Test coverage
`tests/unit/positions/test_reconcilers/`:
- `test_alpaca.py` — 141 lines, 8 tests across success + error paths. **This is the template.**
- `test_kalshi.py` — 125 lines.
- `test_paper.py` — 173 lines.
- `test_ibkr.py` — **Missing.**

The two IBKR string-matches in `tests/unit/positions/` are not anticipating a reconciler:
- `test_ledger.py:161` asserts that `broker="ibkr"` *raises* (validation negative test).
- `test_trade_recorder.py:154` mentions `"ibkr"` as a string label for an unrelated trade-recorder test.

### 2.8 Risk-hierarchy stubs (ADR-003 §6)
`src/sibyl/risk/margin_manager.py` (338 lines) and `src/sibyl/risk/margin_gate.py` (151 lines) **both exist already**. They are oriented at futures (per ADR-003 Phase 1) — `MarginManager.has_margin_for(family.root)` is invoked from `IBKRClient.get_margin_requirements()`. They are scaffolded for the futures use case, not for options margining. Closing F1 does *not* require touching either file.

---

## 3. The Gap (What Has To Be Built)

To make IBKR options visible at `/api/portal/positions/ledger` without adding live trading:

| # | Change | File | Type | Notes |
|---|--------|------|------|-------|
| G1 | Add `"ibkr"` to `VALID_BROKERS` | `src/sibyl/positions/ledger.py:49` | One-line edit | Necessary precondition for any IBKR ledger write. |
| G2 | Pass `asset_class` through `parse_position_data()` and tag `domain` from secType | `src/sibyl/exchanges/ibkr/schemas.py:196` | ~15 lines | OPT → `domain="options"`/`asset_class="us_option"`; STK → `equities`/`equity`; FUT → `futures`/`crypto_futures` (already inferred elsewhere via `parse_contract_details`); FORECASTEX path unchanged. |
| G3 | New `IbkrReconciler` mirroring AlpacaReconciler shape | `src/sibyl/positions/reconcilers/ibkr.py` | ~130 lines | Reads `pos.domain` (filled by G2) instead of hardcoding. Account label `"live:ibkr"` (or `"paper:ibkr"` per env). Async `client.get_positions()` connects via Gateway. Capture errors in `ReconcilerResult.errors`. |
| G4 | Register in package | `src/sibyl/positions/reconcilers/__init__.py` | 2 lines | Add import + `__all__`. |
| G5 | Wire into runner | `scripts/positions_reconcile.py:32-46` | ~3 lines | Add `("ibkr", IbkrReconciler())`. The `--only` flag works without further change. |
| G6 | Tests | `tests/unit/positions/test_reconcilers/test_ibkr.py` | ~150 lines | Mirror `test_alpaca.py`: fake position factory, success path (each option writes with `domain="options"`), error paths (client init failure, get_positions failure, per-row exception isolation), custom account label. Add fixtures for OPT, STK, FUT to verify domain tagging. |
| G7 | Fix options multiplier in IBKR position parsing | `src/sibyl/exchanges/ibkr/client.py:379-405` | ~10 lines | OPT positions need `multiplier=100` (OCC standard) — same class of bug as the futures multiplier hotfix that ADR-003 §0 enumerates. **Without this, every option P&L in the ledger is 100× understated.** |
| G8 | (Optional) cron entry | `deploy/claude-routines/crontab.txt` | 0 lines if G5 alone is enough; the `*/10` runner already picks up new reconcilers in `_build_reconcilers`. | Verify that `IBKR_CLIENT_ID` collision doesn't happen — the connectivity probe holds one client ID, the reconciler would need its own. |

**Optional / out-of-scope for F1:**

| # | Item | Why deferred |
|---|------|--------------|
| O1 | Write enumerated chains/Greeks to a `option_chain_cache` parquet/PG table | F1 is about **positions**, not market data. Chain enumeration is a research surface; the strategic synthesis does not commit to persistence. |
| O2 | Subscribe-and-forward Greeks to OCaml DX `/tmp/sibyl-dx/` | Aligns with ADR-004 §5 (DX as Greeks library for equity-option overlays) but is downstream of having any IBKR options *to* track. Visibility first, hedging second. |
| O3 | OPT branch in `MarginGate` Layer 2.6 | ADR-003 wires margin gating to futures only. Adding option-margin gating is an ADR-005 candidate, not an F1 item. |
| O4 | Anti-correlation dedup for paired option legs | Mirrors the Kalshi correlated-bet rule. Worth flagging in `.claude/rules/` but not blocking visibility. |

---

## 4. Estimate

**Files touched:** 7 (5 edits + 2 new).
**Lines added:** ~310 (130 reconciler + 150 tests + 30 wiring + helpers).
**Lines removed:** 0.
**Complexity:** **2** on a 1-5 scale.

Complexity rationale:
- The reconciler is *structurally identical* to AlpacaReconciler (1.0). The only delta is the per-position domain tag (which is a one-line read of `pos.domain` after G2 lands).
- Two existing bugs surface during the work: VALID_BROKERS gap (G1) and the OPT multiplier (G7). G7 is mechanically trivial but P&L-correctness load-bearing — same severity class as the futures multiplier hotfix that gated ADR-003 (call it 1.5).
- No new ADR, no new schema migration, no new dashboard wiring. The endpoint already serves whatever rows exist.
- Test surface is bounded — mock `client.get_positions()`, mock `ledger`, assert kwargs.

Compared to the AlpacaReconciler complexity baseline (1), this is 2× because of G7's load-bearing nature.

---

## 5. Recommended Sequence

**Single PR.** All seven items are tightly coupled (G3 won't run without G1 + G2; tests can't pass without G3 + G4 + G5; G7 makes the multiplier honest). Splitting buys nothing.

**Build order:**

1. **G2** first — `parse_position_data()` learns `domain` + `asset_class`. Tests for this pure helper drop straight in.
2. **G1** — flip `VALID_BROKERS`. One-line change, but test_ledger.py:161 currently *asserts* "ibkr" raises; that negative test must be flipped to assert success.
3. **G7** — multiplier fix in `_lookup_position_multiplier()`. Add OPT branch returning 100. Confirm no existing test asserts multiplier=1 for OPT — the audit found none.
4. **G3 + G4** — new reconciler + package registration.
5. **G5** — wire into runner.
6. **G6** — tests for G3. ~150 lines mirroring `test_alpaca.py`. Mark integration-equivalent tests (real `IBKRClient` with paper Gateway) as `@pytest.mark.integration`.
7. **Smoke**: run `scripts/positions_reconcile.py --only ibkr --dry-run` on gmk against the live (paper) Gateway and confirm `rows_seen` ≥ 0 with no errors. Then drop `--dry-run` and verify the lessons row + `/api/portal/positions/ledger` filtered to `account=live:ibkr` (or `paper:ibkr`).

**Tests:** ~12 (mirroring `test_alpaca.py`'s 8 + 3 domain-tagging cases for STK/OPT/FUT + 1 for the multiplier fix).

**Estimated landing time:** half a day, including the smoke loop on gmk.

---

## 6. ADR Alignment Check

This work **stays inside the existing ADR envelope** — no scope expansion, no new ADR required.

| ADR | Position |
|-----|----------|
| **ADR-002** | Festina is the production strategy. Visibility of IBKR options ≠ trading IBKR options. F1 is read-only ledger plumbing — strategy stays untouched. |
| **ADR-003 Phase 1** | The §6 MarginGate-at-Layer-2.6 work is **already partially scaffolded** (`margin_manager.py` 338 LOC, `margin_gate.py` 151 LOC) and is **not** required for F1. F1 does not promote IBKR options to live execution; it only writes existing broker truth into the unified positions view. |
| **ADR-004 §5** | "OCaml DX engine remains a Greeks library AND an edge harvester on equity-option overlays" — the F1 work is the *prerequisite* for that overlay path because OCaml DX cannot harvest edges on options it cannot see. F1 does not commit to building the overlay; it builds the visibility layer the overlay would later require. |
| **ADR-004 §7** | Promotion-gate criteria (4 weeks paper soak, settlement events, manual reconciliation, written ADR) are unchanged. F1 puts no positions into trading flow — only into a read-only dashboard. |

**Anti-pattern check:** the strategic synthesis explicitly warns against "build a 500-line MarginManager if a 50-line IbkrReconciler closes the immediate visibility question." This plan is the 130-line reconciler. The 489-line MarginManager+Gate already exists for futures; we do not extend it for options.

**Conflate-check:** "IBKR options visible in dashboard" ≠ "Sibyl trades IBKR options live." F1 ships the first; the second requires a new ADR per ADR-004 §7.

---

## 7. Open Questions for the Operator

1. **Account label.** `"live:ibkr"` vs `"paper:ibkr"`? `IBKRAuth.from_env()` knows from `IBKR_PAPER` (the default port pair 4001/4002 disambiguates). The reconciler should read it and synthesize the label, mirroring how AlpacaReconciler accepts `account=` as a constructor kwarg with a sensible default.

2. **Client-ID collision.** The connectivity probe holds one IB Gateway client ID; the reconciler must use a different one. Recommend `IBKR_RECONCILE_CLIENT_ID` env var with a default (e.g., `42`) distinct from the connectivity probe's default.

3. **Asset-class taxonomy.** `Position.domain` currently has no convention for "options". Strategic synthesis A1 standardizes on `domain="options"` for the equivalent Alpaca path. F1 should follow that convention so the dashboard's `by_domain` summary is consistent across brokers.

4. **OPT multiplier source.** OCC equity options are 100× per contract, but mini-options (deprecated) and index options vary. v1 should hardcode 100 for OPT and log a warning for any contract whose `multiplier` field on the IB contract object disagrees. v2 (Phase 2) can read from the contract object directly — same pattern the futures path uses.
