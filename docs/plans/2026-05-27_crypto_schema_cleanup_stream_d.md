# Stream D — Crypto schema cleanup (gate denominator + v17 schema)

Status: scope, 2026-05-27. Supersedes the "wire 130 NaN features
upstream" framing in `2026-05-26_crypto_nan_upstream_data.md` (which
remains valid for streams A/B/C, but the priority order changes
materially because of the finding below).

## The finding that reframes everything

| Surface | Feature count | NaN today |
|---|---|---|
| `CryptoFeatureExtractor.extract()` declares | **214** | 96 (45%) |
| `crypto_v17` model actually consumes | **65** | **5 (8%)** |
| `crypto_v16b` (prior production) consumes | 53 | (similar; not measured this round) |

The 30% `feature_nan_ratio` gate has been counting NaN over **all
declared features**, including 91 features the trained model never
inputs. The model itself sees a **8% NaN slice**, which is fine — it
imputes those 5 values without quality loss.

**The gate is using the wrong denominator.** Fixing the denominator
unblocks the crypto paper trader immediately, before any upstream
ingest work.

## The 5 v17 NaN keys (actual gap, post-fix)

| Feature | Source | Acquisition cost |
|---|---|---|
| `btc_eth_spread` | cross-asset price ratio | **already in ctx** (`cross_asset_prices`); diagnostic likely missed it — re-check; if real, trivial wiring |
| `eth_tvl_change_7d` | DeFi Llama TVL or covalent | new ingest (~half day) |
| `stablecoin_supply_change_7d` | CoinMetrics USDT/USDC supply or Glassnode | new ingest (~half day) |
| `stablecoin_supply_zscore_30d` | same (computed from supply series) | same as above |
| `stablecoin_tvl_ratio` | DeFi Llama TVL + stablecoin supply | same as above |

**Bottom line:** one stablecoin supply ingest + one TVL ingest fixes 4
of the 5. Diagnostic re-run on `btc_eth_spread` confirms whether it
needs additional work.

## Stream D — the plan

### D1: Gate denominator fix (1 PR, ~2 hours)

`src/sibyl/risk/prediction_quality_gate.py` (or wherever
`feature_nan_ratio` is computed) — gate over **the loaded model's
feature names**, not the extractor's full output. Model exposes its
expected schema via `models/crypto_v17/features.json` already.

```python
# Pseudocode for the change:
model_features = self.model.feature_names  # 65 for v17
relevant = {k: feats[k] for k in model_features if k in feats}
nan_count = sum(1 for v in relevant.values() if v is None or (isinstance(v,float) and math.isnan(v)))
ratio = nan_count / max(1, len(relevant))
```

Sanity rails:
- If the model's feature list has any key the extractor *doesn't*
  produce, that's a real bug (model wants something not declared) —
  raise loudly, don't silently shrink the denominator.
- If `len(relevant)` ≪ `len(model_features)`, also raise — that's a
  feature-extraction failure, not a clean gate.

After D1: paper trader unblocks. C12 (production health) starts
flowing settlement events from crypto again.

### D2: scof_* + microstructure retirement (1 PR, ~30 min)

Per 2026-05-27 decision: `scof_*` is microstructure (minutes
horizon), Sibyl trades hours-to-days. Already covered by VPIN gate.

Drop from extractor declaration:
- `scof_autocorr`, `scof_regime`, `dollar_speed` (3 features)
- Plus the dollar-bar declared-but-unused features for the same
  reason: `dollar_bar_buy_imbalance`, `dollar_bar_duration_var`,
  `dollar_bar_return_autocorr`, `dollar_bar_volume_clock` (4 features)

Keep the producer code in `bar_aggregators.py` — that's reusable
for a future high-frequency strategy. Just remove from the declared
extractor schema.

After D2: 214 → 207 declared features.

### D3: Coin Metrics paid-tier retirement (1 PR, ~30 min)

Per 2026-05-27 decision: defer paid Coin Metrics tier.

Drop from extractor declaration:
- `nvt_ratio` (NVTAdj)
- `realized_cap_change_30d` (CapRealUSD)
- `supply_active_pct` (SplyActPct)

Also update the caller constants (cohort_shadow_daemon.py +
store_loaders.py) to stop attempting to load the empty parquets.
Keep the fetcher's `Authorization: Bearer` codepath — if the user
ever buys the tier, set the env var and these come back without
code changes.

After D3: 207 → 204 declared features.

### D4: Audit-and-retire pass on the remaining 88 "extra" features (1 PR, ~half day)

The diagnostic listed 91 "extra" features (declared but not consumed
by v17). After D2+D3, that drops to ~84. Categorize each:

| Category | Action |
|---|---|
| Future-useful (v18 candidate inputs) | Keep declared, add to v17's known-NaN allowlist |
| Documented orphan with no producer | Retire from extractor |
| Producer exists but never wired | File as small wiring tickets (Stream C from previous doc) |

Sample from the 91:
- `dex_*` (2), `mev_*` (3), `social_*` (2), `news_*` (2) — orphan
  feeds, no producer. **Retire** unless there's a concrete v18 plan.
- `vol_surface_*` (7), `iv_*` (~3), `implied_*` (~2), `vrp_*` (3) —
  Stream B (crypto vol-surface IPC writer) is the producer.
  **Keep declared**; mark known-NaN until Stream B lands.
- `fomc_*` (2) — economics domain produces these; cross-domain
  wiring exists (PR #371). **Keep declared, file C/quick ticket.**
- `econ_*` (5) — same as fomc_*. **Keep declared.**
- `hmm_*` (3) — `HMMDetector` computes in model.py:1130 but doesn't
  stash in context. **Keep declared, 30-min wiring fix.**
- `cross_asset_stress_flag`, `cross_asset_iv` (2) — cross-asset
  ETH/BTC pricing. **Re-check why missing despite ctx having
  cross_asset_prices.**
- `dollar_bar_*` — see D2.
- `adverse_selection_5m`, `kalshi_market_*` etc. — domain-specific
  context the extractor optionally reads. **Audit individually.**

### D5: Schema lock (1 PR, post-D1..D4)

Once retire+keep is settled:
- Pin the new declared count in `models/feature_schema.json` (the
  Phase B substrate from #150).
- Add a CI check: extractor output set must match the declared
  schema. New unused features become declared-deprecated until
  added to a model.
- Update `CryptoFeatureExtractor` docstring to point at the schema
  file as the source of truth.

After D5: future v18+ adds go through schema-first (declare,
document producer, then train), not "ship the model with whatever
the extractor happens to return."

## Sequencing and effort

| PR | Scope | Effort | Features retired | NaN ratio after |
|---|---|---|---|---|
| D1 | Gate denominator | 2h | 0 | **8%** (v17 model NaN over its own inputs) |
| D2 | scof + dollar_bar | 30min | 7 | 8% (same — these weren't in v17) |
| D3 | CM paid retire | 30min | 3 | 8% (same — same reason) |
| D4 | 88-feature audit | half day | est. ~30 | n/a — most retired are not v17 inputs |
| D5 | Schema lock + CI check | 2h | 0 | 8% — but maintained forward |

**D1 alone unblocks production.** D2..D5 are cleanup that prevents the
issue recurring and shrinks audit surface.

## What's intentionally NOT in Stream D

- **Stream A** (caller-side CM constant update) is now subsumed into
  D3.
- **Stream B** (crypto vol-surface IPC writer) is still its own
  multi-day project. After D1 unblocks production, Stream B
  becomes a *predictive-power* improvement (unlocks vol-surface
  features for a v18 model), not a *gating* fix.
- **Stream C/quick** (hmm/ocaml/fomc plumbing) — same. Still
  worth doing; promoted to "small follow-ups" once D1 lands.
- **Stream C/medium** (news/social/dex ingest) — deprioritized.
  These features won't matter until a model is *trained* with
  them as inputs, and that won't happen until they exist for >6m
  of soak. **Defer until v18 planning, or retire entirely in D4.**

## Decision points (open)

1. **Stream B priority post-D1.** Do we still want the crypto
   vol-surface writer as the next big crypto investment, or does
   D1 unblocking production change the priority back to equities
   (Festina) or futures (TSMOM)? Suggestion: defer Stream B
   unless a backtest shows v17 + vol-surface features would beat
   the v7 + Festina baseline.
2. **v18 timeline.** Once D1 lands and crypto signals start
   flowing, do we re-open the tournament cohort with the same 65
   features, or wait for Stream B's vol-surface features to add
   capacity?
3. **D4 audit lead.** Who reviews the 88-feature list? Single
   author + diff review is fine; a planning session probably
   isn't needed.

Recommend deciding (2) and (3) only after D1 ships and we have a
week of paper-trade flow back from crypto.
