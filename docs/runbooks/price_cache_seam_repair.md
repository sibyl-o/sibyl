# Price-cache scale-seam repair runbook

Operator remediation for a **price-cache scale seam** — a same-day close
discontinuity near a dyadic ratio (½, ¼, ⅓, …) between two rows that are both
*present* and both *wrong relative to each other*. It is an ingest artifact, not
a market event: the two sides of the seam are quoted on two different share-count
scales.

There are two ways to get one, and **they have the same repair**:

| Class | Cause | Where the seam sits |
|---|---|---|
| **Un-back-adjusted split** (the dominant case) | The source re-adjusted the name's whole history for a new split, but our daily merge re-fetched only the last `lookback_days`, so the older prefix kept the *pre*-split scale | At the **lookback-window edge**, ≈ `split_date − lookback_days` — roughly **3 years EARLIER than the split** |
| **Genuine corruption** | A bad/partial source response written into the cache | Anywhere; no corporate action explains the ratio |

**Reference incident (OPS #2368) — and the misdiagnosis it caused:** `CRWD`
2023-06-29 close `144.98 → 35.98` (ratio 0.248 ≈ ¼), dollar-volume continuous, a
~4× seam feeding **every rstrat sleeve panel a fabricated −75 % CRWD day**. It
was filed as *"never split, genuine data-scaling error"* — because the operator
asked whether CRWD split **on 2023-06-29**. It did not. It split **4:1 on
2026-07-02**, ~1100 days later — and 1100 was exactly the `lookback_days` in
force. The seam was never at the split; it was one lookback window before it.
The rule below is written so that mistake cannot repeat.

## Why the seam is invisible until an audit finds it

- It sits between two **consecutive present rows**, so the R halt-gap guard
  (`GAP_MAX_CAL_DAYS` in `r_strategies/_common.R`) — which only drops *missing-row*
  gaps — does not catch it. `rstrat_load_returns` books it as a real −75 % day.
- The volume/microstructure sleeves multiply price × volume; a raw seam
  fabricates a return **and** a volume discontinuity on the same bar.

## Detection

The wave-2 P1 T2 auditor flags it (four-leg signature — ratio match, inverse
volume, no retrace, dollar-volume continuity). It runs **weekly**, Sun 02:00 UTC
(`sibyl-price-cache-seam-audit.timer`), one hour before the rstrat panel run it
gates; a finding fires the `price_cache_seam` webhook → Slack `#ops` + a deduped
GitHub incident, and lands in `data/price_cache_seam_audit.json`.

On demand:

```bash
just audit-price-cache                       # audit + alert (exit 1 on a finding)
just audit-price-cache --no-alert            # local run, no webhook
python scripts/audit_price_cache_adjustment.py --data-dir data/equities/prices  # bare detector
```

## Classifying a signature — the decision rule

> **Do NOT ask "did the name split ON the seam date?"** That question is
> systematically wrong for the dominant case and it is what produced the OPS
> #2368 misdiagnosis. An un-back-adjusted split puts the seam at the
> **lookback-window edge**, ≈ `split_date − lookback_days` — about **three years
> before** the split, where of course no corporate action occurred.

Ask instead, for a flagged `(ticker, seam_date, close_ratio)`:

1. **Pull the ticker's FULL split history** — not just the seam date. (Polygon
   `fetch_splits`, or any splits calendar.)
2. **Does any split effective *after* `seam_date` explain the ratio?** For an
   `R:1` forward split the seam's `close_ratio ≈ 1/R` (the newer, re-fetched
   window is quoted on the post-split scale while the prefix is not); for a
   `1:R` reverse split it is `≈ R`. Compare against the auditor's own
   `matched_split_ratio` field.
3. **Corroborate with the offset, don't test on it.** Expect
   `split_date − seam_date ≈ lookback_days` *in force at the ingest that created
   the seam* — **1100** before the M17 bump, **1300** today
   (`EquityIngestion.ingest(..., lookback_days=1300)`). Allow several days of
   slop in both directions: the window edge is set by the *ingest run* that
   followed the ex-date, not by the ex-date itself, and it snaps to a trading day.
4. **Only if no split anywhere in the history explains the ratio** is this a
   genuine corruption seam.

### Worked example — CRWD (OPS #2368), classified correctly

| Field | Value |
|---|---|
| Auditor output | `CRWD 2023-06-29: close_ratio=0.2482 … matched_split_ratio=0.2500` |
| Old question | "Did CRWD split on 2023-06-29?" → **No** → filed as corruption ❌ |
| Step 1 | Full split history: **4:1, effective 2026-07-02** |
| Step 2 | `R = 4` → expected seam ratio `1/4 = 0.25`; observed `0.2482` ✅ |
| Step 3 | `2026-07-02 − 2023-06-29 ≈ 1100 d` = the `lookback_days` then in force ✅ |
| Verdict | **Un-back-adjusted split**, not corruption. The ingest was working as designed; its *bounded window* is the bug. |

Classification does **not** change what you do next — both classes are repaired
by the same full-history overwrite below. It changes the incident narrative and
stops the team hunting a corruption bug that does not exist. Record the split in
the ticket so the next reader does not re-run the wrong test.

**Sanity check on the rule:** the four names found on 2026-08-01 (BKNG −96 %,
KLAC −89.8 %, DD −75.2 %, CRWD +198.8 %) are all consistent with it — a seam
whose ratio matches a real split ~one lookback window later. Expect this class to
**recur at the next split**: nothing in the daily ingest path back-adjusts the
prefix, so the weekly audit is the only thing standing between a split and a
contaminated panel.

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
  Alpaca series itself looks raw — i.e. the **source** is serving unadjusted
  prices, which is a *third* class, distinct from both rows of the table at the
  top: not our stale prefix, but their un-back-adjusted feed. It needs manual
  review (confirm the split, and if real, the adjusted feed — not this tool — is
  the fix). The tool still overwrites with the fresh source data (strictly more
  trustworthy than a cross-epoch merge seam), but flags loudly for review.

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

Re-run the auditor (`just audit-price-cache --no-alert`) to confirm 0 signatures
for the repaired name, then the downstream rstrat panels
(`scripts/run_r_strategies.py`) pick up the corrected series on their next run —
no retrain needed (the seam was a data artifact, not a model change).

Close the GitHub incident the weekly audit opened, and record the *classification*
(which split, which offset) in it — that is what stops the next reader from
re-running the wrong test.

## See also

- `scripts/audit_price_cache_adjustment.py` — the detector (four-leg signature).
- `scripts/price_cache_seam_watch.py` — the scheduled consumer: artifact +
  `price_cache_seam` webhook → Slack + deduped GitHub incident, exit 1 on a find.
- `deploy/systemd-user/sibyl-price-cache-seam-audit.{service,timer}` — weekly
  Sun 02:00 UTC, one hour ahead of `sibyl-r-strategies.timer`.
- `scripts/reingest_ticker_prices.py` — the repair tool.
- `src/sibyl/domains/equities/data/store.py` — `save_prices(..., overwrite=…)`.
- `docs/superpowers/plans/2026-07-24-rstrat-wave2-phase1-breadth.md` §Task 2 —
  the audit gate whose "operator adjustment decision" this runbook fulfils.
