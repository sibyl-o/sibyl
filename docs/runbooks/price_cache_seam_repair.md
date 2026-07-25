# Price-cache scale-seam repair runbook

Operator remediation for a **price-cache scale seam** — a same-day close
discontinuity near a dyadic ratio (½, ¼, ⅓, …) in an equity name that never
split, paid a dividend, or actually crashed. It is data corruption (a "source
seam" at an ingest boundary), not a real corporate action.

**Reference incident (OPS #2368):** `CRWD` 2023-06-29 close `144.98 → 35.98`
(ratio 0.248 ≈ ¼), dollar-volume continuous. CRWD never split and no such crash
occurred, yet the series continues at the new scale — so a ~4× seam sat in the
cache and fed **every rstrat sleeve panel a fabricated −75 % CRWD day**.

## Why the seam is invisible until an audit finds it

- It sits between two **consecutive present rows**, so the R halt-gap guard
  (`GAP_MAX_CAL_DAYS` in `r_strategies/_common.R`) — which only drops *missing-row*
  gaps — does not catch it. `rstrat_load_returns` books it as a real −75 % day.
- The volume/microstructure sleeves multiply price × volume; a raw seam
  fabricates a return **and** a volume discontinuity on the same bar.

## Detection

The wave-2 P1 T2 auditor flags it (four-leg signature — ratio match, inverse
volume, no retrace, dollar-volume continuity):

```
python scripts/audit_price_cache_adjustment.py --data-dir data/equities/prices
```

Any ticker printed with a **split signature** is either a genuinely-unadjusted
split *or* a corruption seam. Decide which with the ground truth: **did the name
actually split on that date?** (Polygon `fetch_splits`, or any splits calendar.)
If NO split occurred, it is a seam → repair it.

## Repair — full-history overwrite re-ingest

**Do NOT use `sibyl ingest equities prices --tickers CRWD`.** The daily ingest
path cannot repair a prefix seam, for two reasons:

1. **Freshness skip** — `EquityIngestion._ingest_prices` calls `_is_fresh`, which
   no-ops the re-fetch when the parquet's mtime is < 24 h old. A same-day repair
   silently does nothing.
2. **Merge + bounded lookback** — it merges via `keep="last"` over only the last
   `lookback_days` (~1100–1300 d ≈ back to ~2023). Rows **older** than the window
   are never re-fetched, so the merge keeps the stale/mis-scaled prefix; a
   partial re-fetch can even introduce a *new* seam at the window edge.

Use the dedicated repair tool, which fetches the **full** available history
(bypassing the freshness cache) and does a whole-file **overwrite**
(`save_prices(..., overwrite=True)`) so no stale prefix can survive, then
verifies the result with the auditor:

```bash
# preview (fetch + verify, no write):
python scripts/reingest_ticker_prices.py --ticker CRWD --dry-run

# repair + verify + write:
python scripts/reingest_ticker_prices.py --ticker CRWD

# several names at once:
python scripts/reingest_ticker_prices.py -t CRWD -t VTRS
```

Requires `ALPACA_API_KEY` + `ALPACA_API_SECRET` (same as `EquityPriceFetcher`).
Runs against `--data-dir data/equities` by default (writes
`data/equities/prices/<TICKER>.parquet`).

### Exit codes

- **0** — every named ticker re-fetched and verified clean (no residual
  signature). The seam is gone.
- **1** — at least one ticker failed to fetch **or** still shows a split
  signature in the freshly-fetched series. A residual signature means the fresh
  Alpaca series itself looks raw — i.e. a **genuine unadjusted split**, a
  different problem than a seam — and needs manual review (confirm the split,
  and if real, the adjusted feed, not this tool, is the fix). The tool still
  overwrites with the fresh source data (strictly more trustworthy than a
  cross-epoch merge seam), but flags loudly for review.

### Safety

- An **empty fetch never overwrites** — the tool refuses to replace an existing
  series with nothing (that would destroy the data) and reports it as a failure.
- **Truncation guard** — a fetch that returns *fewer* rows than the existing
  series is refused (a full-history repair should return ≥ what you have; fewer
  means a partial/glitched fetch that would silently replace good history with a
  short prefix). Pass `--force` only to deliberately shorten a series.
- **Backup before overwrite** — the prior series is copied to a timestamped
  `data/equities/prices/<TICKER>.parquet.bak.<ts>` sidecar before the overwrite,
  so a repair is always reversible.
- The write is atomic (temp file + `os.replace`) under the store's file lock,
  same as every other `EquityDataStore` write.

## After a repair

Re-run the auditor to confirm 0 signatures for the repaired name, then the
downstream rstrat panels (`scripts/run_r_strategies.py`) pick up the corrected
series on their next run — no retrain needed (the seam was a data artifact, not
a model change).

## See also

- `scripts/audit_price_cache_adjustment.py` — the detector (four-leg signature).
- `scripts/reingest_ticker_prices.py` — the repair tool.
- `src/sibyl/domains/equities/data/store.py` — `save_prices(..., overwrite=…)`.
- `docs/superpowers/plans/2026-07-24-rstrat-wave2-phase1-breadth.md` §Task 2 —
  the audit gate whose "operator adjustment decision" this runbook fulfils.
