# Session handoff — 2026-08-02 — data-layer deploy, SIP re-ingest, equities root cause

## Shipped

**PR #1635 MERGED (`abeba5a4`) + DEPLOYED.** Closes the 2026-08-01 data-layer audit
(131 findings). Migration 061 applied on gmk in 0.25s (three nullable columns on
`alpha_event_ledger`: `quote_bid_cents`, `quote_ask_cents`, `quote_observed_at`),
`deploy-local.sh` ran, 43 units restarted, 0 stale. The post-merge hook deferred
correctly on the migration, which is what made the ordering safe.

Verified in live data rather than logs: `crypto_full_ladder` and `shadow_forecaster`
each wrote 1,952 rows with **0 disagreements** on the touch when joined on
`(contract_id, predicted_at)` — the `_PinnedQuotes` fix proven in production. And
`edge_cents` is NULL on exactly the unquoted rows, so the fabricated `model − 50`
edge is gone from the live ledger.

**PR #1644 OPEN** (`claude/datalayer2-2026-08-02`, ~8 commits, 28,875 tests green,
two full panel rounds adopted). Contents: both Alpaca ingesters fixed (feed resolved
once via `resolve_price_feed`, canonical `AlpacaAuth.from_env()` credentials, SIP
recency back-off, atomic parquet swap, per-row `volume_basis` + a consumer that
errors on a mixed store); shadow-contract boot check + rate-limited failure log; the
50c value-screen retired from the scoreboard; and the false "OHLC are feed-invariant"
comment replaced with measurements.

## The equities investigation — READ TASK #30 BEFORE TOUCHING ANYTHING

A full-history SIP re-ingest flipped the equities retrain from **+0.1237** (mono
+0.7) to **−0.0438** (mono −0.7). Six hypotheses refuted by measurement (the added
column, history length, venue-share-as-signal, volume-feature scale breakage,
stale-close label noise, row-fraction split). A panel then found my A/B was
**INVALID** — the two numbers average over different date sets (149 vs 49).

**ROOT CAUSE FOUND (`trainer.py:1004`).** Inside the per-ticker loop:

```python
all_dates = fwd_return.index.tolist()
sample_dates = all_dates[::step]        # step = sample_frequency_days = 5
```

The slice is POSITIONAL and PER TICKER, from each ticker's own index starting at its
own first date. Tickers cluster into ~5 phase classes rather than aligning on a
shared calendar, so the "cross-sections" a cross-sectional ranker trains and is
scored on are an emergent accident of listing dates and halt patterns.

Measured (raw parquet dates, identical code both stores — not a dtype artifact;
both are `datetime64[ns, UTC]`):

| store | sampled dates | FULL(>=200) | mass in full | dates >=10 |
|---|---|---|---|---|
| IEX | 1337 | 302 | 67% | 807 |
| SIP | 816 | 303 | 99% | 303 |

Both stores have ~302 genuinely full cross-sections. `compute_rank_ic` skips dates
with <10 names, so **IEX scores ~807 mostly-small groups (~27 names) while SIP scores
~303 mostly-full ones (~437)**. IEX's IC is measured on an easy ranking problem; SIP's
on the deployed one. That is the +0.124 vs −0.044, and it is a PRE-EXISTING defect
unrelated to the re-ingest — it has shaped every equities number including v7's 0.139.

Panel verdict: CRITICAL, code reading correct, fix (shared calendar) right on the
merits. Two further CRITICALs they raised that I have NOT verified: training groups
are not filtered by minimum size (only scoring is), and a possible walk-forward
embargo/horizon mismatch.

**Decisive next experiment:** fix sampling to a shared calendar, re-run on the SAME
store, and check whether IC collapses toward zero while `n_periods` rises. One run
confirms or kills it.

## Production state (gmk)

- Live price store REVERTED to IEX (v7 was fit on that basis). SIP store preserved at
  `/home/sibyl/backups/equities_prices_sip_20260802T122641.tar.gz`; pre-SIP at
  `equities_prices_iex_20260802T083847.tar.gz`.
- `SIBYL_EQUITY_PRICE_FEED=iex` pinned in `/etc/sibyl/env` (backup taken). This exists
  because `sibyl-ingest-equities.timer` (Mon 06:01) builds `EquityPriceFetcher()`,
  whose default #1635 moved to SIP, and `save_prices` MERGES — so it would have
  spliced SIP rows into IEX history. **REMOVE the pin when a SIP-native model
  promotes.**
- `sibyl-price-cache-seam-audit.timer` enabled.
- Nothing promoted: the retrain gate said REJECT, v7 remains registered production.
- Scratch A/B trees `/home/sibyl/ab_pre_sip`, `ab_sip_nobasis`, `ab_sip_truncated` are
  symlink farms over the real repo with only `data/equities/prices` swapped — safe to
  delete.

## Open tasks

- **#30** equities root cause (above) — highest value, fully written up
- **#26** market baseline: raw-cumulative RPS on the quoted grid, NOT renormalized;
  gate on MARKET mass not model mass (panel-settled design)
- **#29** doctor probe for shadow-vs-production ledger parity (the missing consumer;
  blocked on a one-query-per-probe test constraint)
- **#20** weather: quarantine 1,230 contaminated files STRUCTURALLY (a flag fails open)
- **#28** extract the duplicated Alpaca ingester logic (debt, guarded by a coupling test)

## Method notes worth keeping

- **Four wrong comments shipped in one day**, each load-bearing: two drove bad fixes,
  one misled a panel review, one underwrote a full-history re-ingest. Every one was a
  claim about behaviour that had never been measured.
- **Three instances of "written but never read"**: `quote_observed_at` into
  unpersisted metadata, `volume_basis` as a column nothing consumed,
  `shadow_contract_error` on a method with zero callers. Ask "what consumes this?"
  before claiming a value is recorded.
- `-p no:xdist` collides with pyproject's `-n --dist` and turns every run into a usage
  error that `tail -1` renders as a plausible verdict. In zsh an unquoted `$VAR`
  holding two paths does NOT word-split. Mutation controls that must read literally
  "N passed" caught both.
